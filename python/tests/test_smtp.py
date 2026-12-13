"""The SMTP client: what it sends, and what it refuses to send in clear."""

from __future__ import annotations

import base64
import contextlib
import email
import email.policy
import ipaddress
import quopri
import re
import smtplib
import socket
import socketserver
import ssl
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage

import pytest

from cronplane_actions import (
    AllowedHosts,
    Attachment,
    Egress,
    EgressError,
    SentMessage,
    SmtpClient,
    SmtpError,
)
from cronplane_actions._network import IpAddress
from cronplane_actions._smtp import _Pinned  # pyright: ignore[reportPrivateUsage] # a state no public path reaches

# What ends a line for `str.splitlines`.
LINE_BREAKS = ["\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]
# What a subject, a display name or a file name loses: line breaks, and the
# controls of C0, DEL and C1 at their edges.
NOISE = [*LINE_BREAKS, "\x00", "\t", "\x1f", "\x7f", "\x80", "\x9f"]
# Halves of UTF-16 pairs: the first, the second, and two that a control splits.
HALF_PAIRS = ["\ud800", "\udc00", "\ud83d\x00\ude00"]


def parsed(raw: bytes) -> EmailMessage:
    message = email.message_from_bytes(raw, policy=email.policy.default)
    assert isinstance(message, EmailMessage)
    return message


@dataclass
class Mailbox:
    """A local SMTP server: what it offers and what it received."""

    port: int = 0
    #: The extensions it announces after EHLO.
    offers: list[str] = field(default_factory=list[str])
    #: The recipients it refuses.
    refused: set[str] = field(default_factory=set[str])
    #: Its answer to a refused recipient.
    refusal: bytes = b"550 no such user"
    #: Reads the first 5 MB of a message in 2 s, the rest at once.
    slowly: bool = False
    #: Stops reading once the message starts.
    stalls: bool = False
    #: Closes the connection once the message starts.
    drops: bool = False
    #: Greets with a line that never ends, and keeps the connection open.
    endless: bool = False
    #: Its answer, in the place of the usual one, at a step of a login: AUTH, USER or PASSWORD.
    login_refusals: dict[str, bytes] = field(default_factory=dict[str, bytes])
    #: Its answer to QUIT; None closes the connection without one.
    bye: bytes | None = b"221 bye"
    commands: list[str] = field(default_factory=list[str])
    #: The name each client gave after EHLO.
    hellos: list[str] = field(default_factory=list[str])
    #: Each MAIL command, whole.
    mails: list[str] = field(default_factory=list[str])
    #: The sender and the recipients of each message.
    envelopes: list[tuple[str, list[str]]] = field(default_factory=list[tuple[str, list[str]]])
    #: Each message as the server received it, line ends included.
    raw: list[bytes] = field(default_factory=list[bytes])
    #: Its certificate: STARTTLS goes on in TLS with it, else the server stops.
    tls: ssl.SSLContext | None = None
    #: TLS from the first byte (smtps), with `tls`.
    implicit_tls: bool = False

    @property
    def messages(self) -> list[tuple[str, list[str], EmailMessage]]:
        """Each message with its envelope, parsed when a test reads it: a parse
        in the server thread delays its answer past a short timeout."""
        return [
            (sender, recipients, parsed(raw))
            for (sender, recipients), raw in zip(self.envelopes, self.raw, strict=True)
        ]

    def url(self, host: str = "127.0.0.1", credentials: str = "") -> str:
        return f"smtp://{credentials}{host}:{self.port}"


@pytest.fixture
def mailbox() -> Iterator[Mailbox]:
    box = Mailbox()

    class Session(socketserver.StreamRequestHandler):
        def say(self, line: str) -> None:
            self.wfile.write(line.encode() + b"\r\n")

        def handle(self) -> None:
            # A client that refuses to go on closes the connection.
            with contextlib.suppress(ConnectionError, ssl.SSLError):
                if box.implicit_tls:
                    self.secure()
                if box.endless:
                    self.ramble()
                else:
                    self.talk()

        def secure(self) -> None:
            assert box.tls is not None
            self.connection = box.tls.wrap_socket(self.connection, server_side=True)
            self.rfile = self.connection.makefile("rb")
            self.wfile = self.connection.makefile("wb", buffering=0)

        def keep(self, sender: str, recipients: list[str]) -> None:
            lines: list[bytes] = []
            read = 0
            while (part := self.rfile.readline()) != b".\r\n":
                if box.drops:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    raise ConnectionError
                if box.stalls:
                    time.sleep(3)
                    raise ConnectionError
                if (
                    box.slowly
                    and read < 5_000_000
                    and (read + len(part)) // 1_000_000 > read // 1_000_000
                ):
                    time.sleep(0.4)
                read += len(part)
                lines.append(part)
            raw = b"".join(lines)
            box.envelopes.append((sender, recipients))
            box.raw.append(raw)

        def hello(self, line: str) -> None:
            box.hellos.append(line.partition(" ")[2])
            self.say("250-local")
            for extension in box.offers:
                self.say(f"250-{extension}")
            self.say("250 HELP")

        def quit(self) -> None:
            if box.bye is not None:
                self.wfile.write(box.bye + b"\r\n")

        def log_in(self, line: str) -> None:
            mechanism, _, initial = line.partition(" ")[2].partition(" ")
            if mechanism == "PLAIN":
                box.commands.append(base64.b64decode(initial).decode())
                self.wfile.write(box.login_refusals.get("AUTH", b"235 ok") + b"\r\n")
                return
            said: list[str] = []
            for step, prompt in (("AUTH", b"334 VXNlcm5hbWU6"), ("USER", b"334 UGFzc3dvcmQ6")):
                if step in box.login_refusals:
                    self.wfile.write(box.login_refusals[step] + b"\r\n")
                    return
                self.wfile.write(prompt + b"\r\n")
                said.append(base64.b64decode(self.rfile.readline().strip()).decode())
            box.commands.append(f"LOGIN {' '.join(said)}")
            self.wfile.write(box.login_refusals.get("PASSWORD", b"235 ok") + b"\r\n")

        def ramble(self) -> None:
            self.wfile.write(b"220 " + b"a" * 20_000)
            self.rfile.read()

        def talk(self) -> None:
            self.say("220 local")
            sender, recipients = "", list[str]()
            while line := self.rfile.readline().decode(errors="replace").rstrip("\r\n"):
                verb = line.split(" ")[0].upper()
                box.commands.append(verb)
                if verb == "EHLO":
                    self.hello(line)
                elif verb == "STARTTLS":
                    self.say("220 go ahead")
                    if box.tls is None:
                        return
                    self.secure()
                elif verb == "MAIL":
                    box.mails.append(line)
                    sender, recipients = line.partition("<")[2].partition(">")[0], []
                    self.say("250 ok")
                elif verb == "RCPT":
                    recipient = line.partition("<")[2].partition(">")[0]
                    if recipient in box.refused:
                        self.wfile.write(box.refusal + b"\r\n")
                    else:
                        recipients.append(recipient)
                        self.say("250 ok")
                elif verb == "DATA":
                    self.say("354 go")
                    self.keep(sender, recipients)
                    self.say("250 kept")
                elif verb == "RSET":
                    sender, recipients = "", []
                    self.say("250 ok")
                elif verb == "QUIT":
                    self.quit()
                    return
                elif verb == "AUTH":
                    self.log_in(line)

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Session)
    # A client that never closes its connection must not hold the test.
    server.daemon_threads = True
    server.block_on_close = False
    box.port = server.server_address[1]
    # shutdown waits for the next poll: 0.5 s by default, at the end of each test.
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield box
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="session")
def certificates(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, ssl.SSLContext]:
    """A test CA (its file) and a server context with a certificate of
    `relay.test` it signs."""
    folder = tmp_path_factory.mktemp("tls")

    def openssl(*arguments: str) -> None:
        subprocess.run(["openssl", *arguments], cwd=folder, check=True, capture_output=True)  # noqa: S603, S607 # fixed arguments, the openssl of the machine

    ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
    openssl(
        "req",
        "-x509",
        *ec,
        "-keyout",
        "ca.key",
        "-out",
        "ca.pem",
        "-days",
        "1",
        "-subj",
        "/CN=test CA",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign",
    )
    openssl("req", *ec, "-keyout", "relay.key", "-out", "relay.csr", "-subj", "/CN=relay.test")
    (folder / "relay.ext").write_text(
        "subjectAltName=DNS:relay.test\nbasicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
        "authorityKeyIdentifier=keyid\n"
    )
    openssl(
        "x509",
        "-req",
        "-in",
        "relay.csr",
        "-CA",
        "ca.pem",
        "-CAkey",
        "ca.key",
        "-CAcreateserial",
        "-days",
        "1",
        "-extfile",
        "relay.ext",
        "-out",
        "relay.pem",
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "relay.pem", folder / "relay.key")
    return str(folder / "ca.pem"), context


def far(
    mailbox: Mailbox, ca_file: str | None = None, **options: AllowedHosts | Egress
) -> SmtpClient:
    """A client for which `relay.test` is another machine, connected to the mailbox."""

    def resolve(host: str, _port: int) -> Sequence[IpAddress]:
        names = {
            "relay.test": ["203.0.113.5"],
            "elsewhere.test": ["203.0.113.7"],
            "inside.test": ["10.0.0.5"],
            "void.test": [],
        }
        return [ipaddress.ip_address(a) for a in names.get(host, ["127.0.0.1"])]

    def connect(_address: IpAddress, _port: int, timeout: float) -> socket.socket:
        return socket.create_connection(("127.0.0.1", mailbox.port), timeout=timeout)

    egress = options.get("egress", Egress.ANY)
    allowed, plain = options.get("allowed"), options.get("plain")
    assert isinstance(egress, Egress)
    assert not isinstance(allowed, Egress)
    assert not isinstance(plain, Egress)
    return SmtpClient(
        egress, allowed, plain, timeout=5, ca_file=ca_file, resolve=resolve, connect=connect
    )


def send(client: SmtpClient, url: str, **message: str | None) -> None:
    client.send(
        url,
        sender=message.get("sender") or "flows@example.com",
        to=["ops@example.com", "dev@example.com"],
        subject=message.get("subject") or "Taux mis à jour",
        text="Le taux a changé.",
        html=message.get("html"),
    )


def test_a_message_goes_to_this_machine_in_clear(mailbox: Mailbox) -> None:
    send(SmtpClient(Egress.ANY, timeout=5), mailbox.url(), html="<p>Le taux a <b>changé</b>.</p>")
    sender, recipients, message = mailbox.messages[0]
    assert (sender, recipients) == ("flows@example.com", ["ops@example.com", "dev@example.com"])
    assert (message["Subject"], message["To"]) == (
        "Taux mis à jour",
        "ops@example.com, dev@example.com",
    )
    # In UTC, as the TypeScript library writes it: `-0000` is a time zone not known.
    date = rb"\r\nDate: [A-Z][a-z]{2}, \d\d [A-Z][a-z]{2} \d{4} \d\d:\d\d:\d\d \+0000\r\n"
    assert re.search(date, mailbox.raw[0]) is not None
    assert message["Message-ID"]
    text, html = message.get_body(("plain",)), message.get_body(("html",))
    assert text is not None
    assert html is not None
    assert text.get_content().strip() == "Le taux a changé."
    assert "<b>changé</b>" in html.get_content()
    assert "STARTTLS" not in mailbox.commands


def test_a_message_never_leaves_this_machine_in_clear(mailbox: Mailbox) -> None:
    with pytest.raises(
        SmtpError,
        match=re.escape(
            f"relay.test:{mailbox.port} does not offer STARTTLS: what leaves this machine is "
            "encrypted, unless the step names the host in network.plain"
        )
        + "$",
    ):
        send(far(mailbox), mailbox.url("relay.test"))
    assert mailbox.commands == ["EHLO"], "nothing of the message was sent"


def test_a_server_that_offers_starttls_gets_the_message_encrypted_only(mailbox: Mailbox) -> None:
    mailbox.offers = ["STARTTLS"]
    with pytest.raises(SmtpError, match=re.escape("relay.test")):
        send(far(mailbox), mailbox.url("relay.test"))
    assert mailbox.commands == ["EHLO", "STARTTLS"]
    assert mailbox.messages == []


def test_a_step_names_the_server_it_reaches_in_clear(mailbox: Mailbox) -> None:
    plain = AllowedHosts.parse(f"relay.test:{mailbox.port}")
    assert plain is not None
    send(far(mailbox, plain=plain), mailbox.url("relay.test"))
    assert len(mailbox.messages) == 1
    with pytest.raises(SmtpError, match=re.escape("does not offer STARTTLS")):
        send(far(mailbox, plain=plain), mailbox.url("inside.test"))


def test_smtps_is_tls_from_the_first_byte(mailbox: Mailbox) -> None:
    with pytest.raises(SmtpError, match=re.escape("127.0.0.1: TLS")):
        send(SmtpClient(Egress.ANY, timeout=5), mailbox.url().replace("smtp://", "smtps://"))
    assert mailbox.messages == []


def test_the_credentials_of_the_url_log_the_step_in(mailbox: Mailbox) -> None:
    mailbox.offers = ["AUTH PLAIN"]
    send(SmtpClient(Egress.ANY, timeout=5), mailbox.url(credentials="bot%40example.com:p%3Ass@"))
    assert "\0bot@example.com\0p:ss" in mailbox.commands
    assert len(mailbox.messages) == 1


def test_the_rules_of_the_step_and_of_the_worker_apply_before_any_connection(
    mailbox: Mailbox,
) -> None:
    allowed = AllowedHosts.parse("smtp.example.com:587")
    assert allowed is not None
    with pytest.raises(EgressError, match=r"relay\.test:.* is not one of the hosts"):
        send(far(mailbox, allowed=allowed), mailbox.url("relay.test"))
    with pytest.raises(
        EgressError,
        match=re.escape(
            "inside.test resolves to 10.0.0.5, not a public address: this worker lets its "
            "steps reach public addresses only"
        )
        + "$",
    ):
        send(far(mailbox, egress=Egress.PUBLIC), mailbox.url("inside.test"))
    with pytest.raises(SmtpError, match=re.escape("void.test: the name resolves to no address")):
        send(far(mailbox), mailbox.url("void.test"))
    assert mailbox.commands == []


def test_a_server_that_does_not_answer_is_an_error() -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        port = taken.getsockname()[1]
    with pytest.raises(SmtpError, match=re.escape(f"127.0.0.1:{port}: no connection")):
        send(SmtpClient(Egress.ANY, timeout=5), f"smtp://127.0.0.1:{port}")


def test_a_refusal_of_every_recipient_is_an_error_that_names_each(mailbox: Mailbox) -> None:
    mailbox.refused = {"ops@example.com", "dev@example.com"}
    why = (
        "the server refused every recipient: ops@example.com (550 no such user), "
        "dev@example.com (550 no such user)"
    )
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        send(SmtpClient(Egress.ANY, timeout=5), mailbox.url())


#: The error of a URL whose port cannot be read: it names no part of the URL.
NO_PORT = r"^the URL of the server has no valid port: percent-encode the user and the password$"
NOT_ENCODED = r"^the user or the password of the URL of the server is not percent-encoded$"


@pytest.mark.parametrize(
    ("url", "why"),
    [
        ("http://127.0.0.1", r"^the URL of the server starts with smtp:// or smtps://$"),
        ("not a url", r"^the URL of the server starts with smtp:// or smtps://$"),
        ("http://127.0.0.1/smtp://", r"^the URL of the server starts with smtp:// or smtps://$"),
        ("smtp", r"^the URL of the server starts with smtp:// or smtps://$"),
        ("smtp://", r"^the URL of the server has no host$"),
        ("smtp:///path", r"^the URL of the server has no host$"),
        ("smtp://u:pw@", r"^the URL of the server has no host$"),
        ("smtp://u:pw@:587", r"^the URL of the server has no host$"),
        ("smtp://:587/", r"^the URL of the server has no host$"),
        ("smtp://127.0.0.1:port", NO_PORT),
        ("smtp://127.0.0.1:0", NO_PORT),
        ("smtp://127.0.0.1/path", NO_PORT),
        ("smtp://127.0.0.1/smtp://", NO_PORT),
        ("smtp://127.0.0.1/x://\u00e9@127.0.0.1", NO_PORT),
        ("smtp://127.0.0.1?", NO_PORT),
        ("smtp://127.0.0.1#", NO_PORT),
        ("smtp://bot:p@127.0.0.1:65536", NO_PORT),
        ("smtp://bot:p%ss@127.0.0.1", NOT_ENCODED),
        ("smtp://bot:%ff@127.0.0.1", NOT_ENCODED),
        ("smtp://b%zz:p@127.0.0.1", NOT_ENCODED),
        ("smtp://bot:p[ss@127.0.0.1", NOT_ENCODED),
        ("smtp://bot:p]ss@127.0.0.1", NOT_ENCODED),
        ("smtp://bot:p\u00e9ss@127.0.0.1", NOT_ENCODED),
        ("smtp://b\u00e9:p@127.0.0.1", NOT_ENCODED),
        # What NFKC makes `a/c`: the error of urlsplit shows the password.
        ("smtp://bot:p\u2100ss@127.0.0.1", NOT_ENCODED),
        ("smtp://bot:p[s@s@127.0.0.1", NOT_ENCODED),
        ("smtp://bot:p@[zz]", NO_PORT),
        ("smtp://bot:p@[::1", NO_PORT),
    ],
)
def test_the_url_of_the_server_is_smtp_or_smtps_with_a_host(url: str, why: str) -> None:
    with pytest.raises(SmtpError, match=why):
        send(SmtpClient(Egress.ANY), url)


@pytest.mark.parametrize(
    "url",
    [
        "smtp://bot:se/cret@relay.test",
        "smtp://bot:se#cret@relay.test:25",
        "smtp://bot:2024/cret@relay.test",
        "smtp://bot:2024?cret@relay.test",
        "smtp://bot:2024#cret@relay.test",
    ],
)
def test_a_password_not_percent_encoded_stays_out_of_the_error(url: str) -> None:
    with pytest.raises(SmtpError, match=NO_PORT) as caught:
        send(SmtpClient(Egress.ANY), url)
    assert "bot" not in str(caught.value)
    assert "cret" not in str(caught.value)
    assert "2024" not in str(caught.value)


@pytest.mark.parametrize(
    "url",
    [
        "smtp://bot:se\u2100cret@relay.test",
        "smtp://bot:se\u2100cret",
        "smtp://bot:cret@[zz]",
        "smtp://bot:2024cret/@relay.test",
    ],
)
def test_the_error_of_a_url_keeps_no_error_that_shows_the_password(url: str) -> None:
    with pytest.raises(SmtpError) as caught:
        send(SmtpClient(Egress.ANY), url)
    assert "cret" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_a_message_has_a_recipient(mailbox: Mailbox) -> None:
    client = SmtpClient(Egress.ANY, timeout=5)
    with pytest.raises(SmtpError, match=r"^a message has one recipient at least$"):
        client.send(mailbox.url(), sender="a@example.com", to=[], subject="x", text="y")
    assert mailbox.commands == []


def test_a_subject_adds_no_header(mailbox: Mailbox) -> None:
    sending(mailbox, subject="Rates\r\nBcc: all@example.com")
    _, recipients, message = mailbox.messages[0]
    assert recipients == ["ops@example.com"]
    assert message["Subject"] == "RatesBcc: all@example.com"
    assert message["Bcc"] is None


def test_the_default_ports_are_those_of_submission(mailbox: Mailbox) -> None:
    ports: list[int] = []

    def connect(_address: IpAddress, port: int, timeout: float) -> socket.socket:
        ports.append(port)
        return socket.create_connection(("127.0.0.1", mailbox.port), timeout=timeout)

    send(SmtpClient(Egress.ANY, timeout=5, connect=connect), "smtp://127.0.0.1")
    with pytest.raises(SmtpError, match=re.escape("TLS")):
        send(SmtpClient(Egress.ANY, timeout=5, connect=connect), "smtps://127.0.0.1")
    assert ports == [587, 465]


def test_the_copies_are_in_the_cc_header_and_get_the_message(mailbox: Mailbox) -> None:
    SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="flows@example.com",
        to=["ops@example.com"],
        cc=["boss@example.com", "audit@example.com"],
        subject="Taux mis à jour",
        text="Le taux a changé.",
    )
    _, recipients, message = mailbox.messages[0]
    assert recipients == ["ops@example.com", "boss@example.com", "audit@example.com"]
    assert message["Cc"] == "boss@example.com, audit@example.com"


def test_a_message_without_copies_has_no_cc_header(mailbox: Mailbox) -> None:
    send(SmtpClient(Egress.ANY, timeout=5), mailbox.url())
    assert "Cc" not in mailbox.messages[0][2]


def test_the_blind_copies_get_the_message_and_are_in_no_header(mailbox: Mailbox) -> None:
    SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="flows@example.com",
        to=["ops@example.com"],
        bcc=["archive@example.com"],
        subject="Taux mis à jour",
        text="Le taux a changé.",
    )
    _, recipients, message = mailbox.messages[0]
    assert recipients == ["ops@example.com", "archive@example.com"]
    assert "archive@example.com" not in message.as_string()


def test_a_reply_address_gives_the_reply_to_header(mailbox: Mailbox) -> None:
    SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="flows@example.com",
        to=["ops@example.com"],
        reply_to="support@example.com",
        subject="Taux mis à jour",
        text="Le taux a changé.",
    )
    assert mailbox.messages[0][2]["Reply-To"] == "support@example.com"


def test_a_message_without_a_reply_address_has_no_reply_to_header(mailbox: Mailbox) -> None:
    send(SmtpClient(Egress.ANY, timeout=5), mailbox.url())
    assert "Reply-To" not in mailbox.messages[0][2]


@pytest.mark.parametrize(
    ("cc", "reply_to"),
    [
        (["boss@example.com\nBcc: all@example.com"], None),
        ([], "support@example.com\nBcc: all@example.com"),
    ],
)
def test_a_copy_or_a_reply_address_on_two_lines_is_refused_before_any_connection(
    mailbox: Mailbox, cc: list[str], reply_to: str | None
) -> None:
    with pytest.raises(SmtpError, match=re.escape("is not one address")):
        SmtpClient(Egress.ANY, timeout=5).send(
            mailbox.url(),
            sender="flows@example.com",
            to=["ops@example.com"],
            cc=cc,
            reply_to=reply_to,
            subject="Taux",
            text="x",
        )
    assert mailbox.commands == []


def test_an_attachment_goes_with_its_name_and_type_beside_the_text_and_html(
    mailbox: Mailbox,
) -> None:
    SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="flows@example.com",
        to=["ops@example.com"],
        subject="Taux mis à jour",
        text="Le taux a changé.",
        html="<p>Le taux a changé.</p>",
        attachments=[Attachment("rates.csv", "text/csv", b"day,rate\n2026-12-10,0.92\n")],
    )
    message = mailbox.messages[0][2]
    text, html = message.get_body(("plain",)), message.get_body(("html",))
    assert text is not None
    assert html is not None
    assert text.get_content().strip() == "Le taux a changé."
    assert html.get_content().strip() == "<p>Le taux a changé.</p>"
    [attached] = list(message.iter_attachments())
    assert attached.get_filename() == "rates.csv"
    assert attached.get_content_type() == "text/csv"
    assert attached.get_payload(decode=True) == b"day,rate\n2026-12-10,0.92\n"


def test_two_attachments_go_in_the_order_given(mailbox: Mailbox) -> None:
    SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="flows@example.com",
        to=["ops@example.com"],
        subject="Taux",
        text="x",
        attachments=[
            Attachment("rates.csv", "text/csv", b"a"),
            Attachment("report.pdf", "application/pdf", b"%PDF-1.7"),
        ],
    )
    attached = list(mailbox.messages[0][2].iter_attachments())
    assert [(a.get_filename(), a.get_content_type()) for a in attached] == [
        ("rates.csv", "text/csv"),
        ("report.pdf", "application/pdf"),
    ]


def test_an_attachment_name_with_accents_arrives_readable(mailbox: Mailbox) -> None:
    SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="flows@example.com",
        to=["ops@example.com"],
        subject="Taux",
        text="x",
        attachments=[Attachment("relevé de décembre.csv", "text/csv", b"a")],
    )
    [attached] = list(mailbox.messages[0][2].iter_attachments())
    assert attached.get_filename() == "relevé de décembre.csv"


@pytest.fixture
def fixed_stamps(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same Date and Message-ID for every message: the same size each time."""

    def fixed(_moment: datetime) -> str:
        return "Thu, 10 Dec 2026 09:00:00 +0000"

    monkeypatch.setattr("cronplane_actions._smtp.format_datetime", fixed)
    monkeypatch.setattr("cronplane_actions._smtp.uuid4", lambda: uuid.UUID(int=1))


def send_rates(client: SmtpClient, mailbox: Mailbox) -> None:
    client.send(
        mailbox.url(),
        sender="flows@example.com",
        to=["ops@example.com"],
        subject="Taux",
        text="x",
        attachments=[Attachment("rates.csv", "text/csv", b"day,rate\n" * 1000)],
    )


@pytest.mark.usefixtures("fixed_stamps")
def test_a_message_at_the_size_limit_goes_and_one_byte_more_is_refused(mailbox: Mailbox) -> None:
    send_rates(SmtpClient(Egress.ANY, timeout=5), mailbox)
    size = len(mailbox.raw[0])
    send_rates(SmtpClient(Egress.ANY, timeout=5, max_size=size), mailbox)
    assert len(mailbox.messages) == 2
    commands = len(mailbox.commands)
    with pytest.raises(
        SmtpError, match=re.escape(f"is {size} bytes, over the {size - 1} bytes a message may have")
    ):
        send_rates(SmtpClient(Egress.ANY, timeout=5, max_size=size - 1), mailbox)
    assert len(mailbox.commands) == commands, "no connection"


def test_a_message_has_25_mb_at_most_by_default(mailbox: Mailbox) -> None:
    # base64 writes 57 bytes in a line of 78 (76 + CRLF): 18.2 MB of file is
    # 24.9 MB sent, 18.4 MB is 25.2 MB.
    def send_file(size: int) -> None:
        SmtpClient(Egress.ANY, timeout=30).send(
            mailbox.url(),
            sender="flows@example.com",
            to=["ops@example.com"],
            subject="Export",
            text="x",
            attachments=[Attachment("export.bin", "application/octet-stream", bytes(size))],
        )

    send_file(18_200_000)
    assert len(mailbox.messages) == 1
    with pytest.raises(SmtpError, match=re.escape("over the 25000000 bytes")):
        send_file(18_400_000)


def test_recipients_the_server_refuses_beside_accepted_ones_are_given_back(
    mailbox: Mailbox,
) -> None:
    mailbox.refused = {"gone@example.com"}
    sent = SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="flows@example.com",
        to=["ops@example.com", "gone@example.com"],
        subject="Taux",
        text="x",
    )
    assert sent.refused == {"gone@example.com": "550 no such user"}
    assert mailbox.messages[0][1] == ["ops@example.com"]


def test_the_sending_gives_back_the_message_id(mailbox: Mailbox) -> None:
    sent = SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(), sender="flows@example.com", to=["ops@example.com"], subject="T", text="x"
    )
    assert sent.message_id == mailbox.messages[0][2]["Message-ID"]
    assert sent.message_id.startswith("<")


def test_an_address_with_a_display_name_keeps_it_in_the_header_and_not_in_the_envelope(
    mailbox: Mailbox,
) -> None:
    SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="Robot <robot@example.com>",
        to=["Ops <ops@example.com>"],
        cc=["Boss <boss@example.com>"],
        reply_to="Support <support@example.com>",
        subject="Taux",
        text="x",
    )
    sender, recipients, message = mailbox.messages[0]
    assert (sender, recipients) == ("robot@example.com", ["ops@example.com", "boss@example.com"])
    assert (message["From"], message["To"], message["Cc"], message["Reply-To"]) == (
        "Robot <robot@example.com>",
        "Ops <ops@example.com>",
        "Boss <boss@example.com>",
        "Support <support@example.com>",
    )


def test_a_display_name_with_accents_arrives_readable(mailbox: Mailbox) -> None:
    SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="Équipe Données <data@example.com>",
        to=["ops@example.com"],
        subject="Taux",
        text="x",
    )
    assert mailbox.messages[0][2]["From"] == "Équipe Données <data@example.com>"
    assert b"=?utf-8?" in mailbox.raw[0], "the name is encoded on the wire"


@pytest.mark.parametrize(
    "item",
    [
        "ops@example.com, dev@example.com",
        "Smith, Bob <bob@example.com>",
        "ops",
        "",
        "a,b@example.com",
        "x;y@example.com",
        "c@example.com\x00",
        "a(b)@example.com",
        'a"b@example.com',
        "a\x85b@example.com",
        "a\ufeffb@example.com",
        "a\udc00b@example.com",
        "\ud800a@example.com",
        "group:a@example.com",
        "Ops <group:a@example.com>",
        "a@example.com:",
        "a@[IPv6:2001:db8::1]",
        "a\\b@example.com",
        "a\x80@example.com",
        "a@\x9fexample.com",
        "Ops <a@example.com\\>",
        "=?utf-8?B?YQ0KQg==?=@example.com",
        "Ops <a@=?utf-8?Q?x?=>",
    ],
)
def test_an_item_that_is_not_one_address_is_refused_before_any_connection(
    mailbox: Mailbox, item: str
) -> None:
    with pytest.raises(SmtpError, match=re.escape(f"{item!r} is not one address")):
        SmtpClient(Egress.ANY, timeout=5).send(
            mailbox.url(), sender="flows@example.com", to=[item], subject="T", text="x"
        )
    assert mailbox.commands == []


def test_a_quoted_name_with_a_comma_is_one_address(mailbox: Mailbox) -> None:
    SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="flows@example.com",
        to=['"Smith, Bob" <bob@example.com>'],
        subject="T",
        text="x",
    )
    assert mailbox.messages[0][1] == ["bob@example.com"]


def test_a_session_without_a_socket_reads_no_answer() -> None:
    near, far = socket.socketpair()
    # A read of the socket given would wait for a line that never comes.
    near.settimeout(0.5)
    why = r"^please run connect\(\) first$"
    with near, far, pytest.raises(smtplib.SMTPServerDisconnected, match=why):
        _Pinned(near, "relay.test").getreply()


def test_an_answer_line_of_8192_bytes_with_its_crlf_goes_one_more_is_no_smtp_answer(
    mailbox: Mailbox,
) -> None:
    # "250-", the extension, then CRLF.
    mailbox.offers = ["X" * (8192 - 6)]
    sending(mailbox)
    mailbox.offers = ["X" * (8192 - 5)]
    why = f"127.0.0.1:{mailbox.port}: not an SMTP answer: a line over 8192 bytes"
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        sending(mailbox)
    assert len(mailbox.messages) == 1


def test_a_line_that_never_ends_is_no_smtp_answer_before_the_timeout(mailbox: Mailbox) -> None:
    mailbox.endless = True
    why = f"127.0.0.1:{mailbox.port}: not an SMTP answer: a line over 8192 bytes"
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        sending(mailbox)


def test_an_answer_of_100_lines_goes_one_of_101_is_no_smtp_answer(mailbox: Mailbox) -> None:
    # EHLO answers a line, one per extension, then its last line.
    mailbox.offers = [f"X-{number}" for number in range(98)]
    sending(mailbox)
    mailbox.offers.append("X-98")
    why = f"127.0.0.1:{mailbox.port}: not an SMTP answer: over 100 lines"
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        sending(mailbox)
    assert len(mailbox.messages) == 1


def test_halves_of_a_pair_that_a_dropped_control_separates_stay_apart_in_a_subject(
    mailbox: Mailbox,
) -> None:
    sending(mailbox, subject="Taux\ud83d\x00\ude00Q4")
    assert mailbox.messages[0][2]["Subject"] == "Taux\ufffd\ufffdQ4"


@pytest.mark.parametrize("noise", NOISE)
def test_a_subject_arrives_without_its_controls_and_line_breaks(
    mailbox: Mailbox, noise: str
) -> None:
    sending(mailbox, subject=f"Taux{noise}Q4")
    assert mailbox.messages[0][2]["Subject"] == "TauxQ4"


def test_a_whole_utf16_pair_goes_in_a_display_name(mailbox: Mailbox) -> None:
    sending(mailbox, to=["Équipe 📈 <ops@example.com>"])
    assert mailbox.messages[0][1] == ["ops@example.com"]


def test_half_of_a_utf16_pair_in_the_subject_or_a_body_arrives_as_the_replacement_character(
    mailbox: Mailbox,
) -> None:
    sending(mailbox, subject="Taux\ud800Q4", text="a\udc00b", html="<p>c\ud83dd</p>")
    message = mailbox.messages[0][2]
    text, html = message.get_body(("plain",)), message.get_body(("html",))
    assert text is not None
    assert html is not None
    assert message["Subject"] == "Taux\ufffdQ4"
    assert text.get_content().strip() == "a\ufffdb"
    assert html.get_content().strip() == "<p>c\ufffdd</p>"


@pytest.mark.parametrize("noise", [*NOISE, *HALF_PAIRS])
@pytest.mark.parametrize("name", ["Ann{}Lee", '"Ann{}Lee"', '"AnnLee" {}'])
def test_a_display_name_arrives_without_its_controls_line_breaks_and_half_pairs(
    mailbox: Mailbox, noise: str, name: str
) -> None:
    sending(mailbox, to=[f"{name.format(noise)} <a@example.com>"])
    [address] = mailbox.messages[0][2]["To"].addresses
    assert (address.display_name, address.addr_spec) == ("AnnLee", "a@example.com")


def test_a_quoted_name_with_an_escaped_space_is_one_address(mailbox: Mailbox) -> None:
    sending(mailbox, to=['"Bob\\ Lee" <bob@example.com>'])
    [address] = mailbox.messages[0][2]["To"].addresses
    assert mailbox.messages[0][1] == ["bob@example.com"]
    assert (address.display_name, address.addr_spec) == ("Bob Lee", "bob@example.com")


def test_a_quoted_display_name_with_an_angle_bracket_arrives_clean_as_a_whole(
    mailbox: Mailbox,
) -> None:
    sending(mailbox, to=['"Ann<\x00Lee" <a@example.com>'])
    [address] = mailbox.messages[0][2]["To"].addresses
    assert (address.display_name, address.addr_spec) == ("Ann<Lee", "a@example.com")


@pytest.mark.parametrize(
    ("part", "header"),
    [("sender", "From"), ("to", "To"), ("cc", "Cc"), ("bcc", None), ("reply_to", "Reply-To")],
)
def test_a_display_name_arrives_cleaned_in_any_part(
    mailbox: Mailbox, part: str, header: str | None
) -> None:
    item = "Ann\u2028\x00\ud800Lee <a@example.com>"
    parts: dict[str, object] = {"sender": "flows@example.com", "to": ["ops@example.com"]}
    parts[part] = item if part in {"sender", "reply_to"} else [item]
    sending(mailbox, **parts)
    sender, recipients, message = mailbox.messages[0]
    assert ("a@example.com" in [sender, *recipients]) == (part != "reply_to")
    if header is not None:
        [address] = message[header].addresses
        assert (address.display_name, address.addr_spec) == ("AnnLee", "a@example.com")


@pytest.mark.parametrize("part", ["sender", "to", "cc", "bcc", "reply_to"])
def test_every_address_of_a_message_is_one_address(mailbox: Mailbox, part: str) -> None:
    two = "ops@example.com, dev@example.com"
    parts: dict[str, str | list[str]] = {"sender": "flows@example.com", "to": ["a@example.com"]}
    parts[part] = two if part in {"sender", "reply_to"} else [two]
    with pytest.raises(SmtpError, match=re.escape(f"{two!r} is not one address")):
        SmtpClient(Egress.ANY, timeout=5).send(mailbox.url(), subject="T", text="x", **parts)  # pyright: ignore[reportArgumentType] # each part has the type of its parameter
    assert mailbox.commands == []


def test_a_message_with_html_and_no_text_goes_as_html_alone(mailbox: Mailbox) -> None:
    SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="flows@example.com",
        to=["ops@example.com"],
        subject="Taux",
        html="<p>Le taux a changé.</p>",
    )
    message = mailbox.messages[0][2]
    assert message.get_content_type() == "text/html"
    assert message.get_content().strip() == "<p>Le taux a changé.</p>"


def test_a_message_without_text_nor_html_is_refused_before_any_connection(
    mailbox: Mailbox,
) -> None:
    with pytest.raises(SmtpError, match=r"^a message has a text or an HTML body$"):
        SmtpClient(Egress.ANY, timeout=5).send(
            mailbox.url(), sender="flows@example.com", to=["ops@example.com"], subject="T"
        )
    assert mailbox.commands == []


def test_starttls_sends_the_message_to_a_server_whose_certificate_has_its_name(
    mailbox: Mailbox, certificates: tuple[str, ssl.SSLContext]
) -> None:
    ca_file, mailbox.tls = certificates
    mailbox.offers = ["STARTTLS"]
    send(far(mailbox, ca_file), mailbox.url("relay.test"))
    assert "STARTTLS" in mailbox.commands
    assert len(mailbox.messages) == 1


def test_smtps_sends_the_message_to_a_server_whose_certificate_has_its_name(
    mailbox: Mailbox, certificates: tuple[str, ssl.SSLContext]
) -> None:
    ca_file, mailbox.tls = certificates
    mailbox.implicit_tls = True
    send(far(mailbox, ca_file), mailbox.url("relay.test").replace("smtp://", "smtps://"))
    assert len(mailbox.messages) == 1


def test_the_name_and_the_connection_get_the_port_and_the_timeout(mailbox: Mailbox) -> None:
    resolved: list[int] = []
    connected: list[tuple[int, float]] = []

    def resolve(_host: str, port: int) -> Sequence[IpAddress]:
        resolved.append(port)
        return [ipaddress.ip_address("127.0.0.1")]

    def connect(_address: IpAddress, port: int, timeout: float) -> socket.socket:
        connected.append((port, timeout))
        return socket.create_connection(("127.0.0.1", mailbox.port), timeout=timeout)

    send(SmtpClient(Egress.ANY, timeout=7, resolve=resolve, connect=connect), mailbox.url())
    assert resolved == [mailbox.port]
    assert connected == [(mailbox.port, 7)]


def test_a_refusal_answer_that_is_not_utf_8_stays_readable(mailbox: Mailbox) -> None:
    mailbox.refused, mailbox.refusal = {"gone@example.com"}, b"550 utilisateur \xe9tranger"
    sent = SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="flows@example.com",
        to=["ops@example.com", "gone@example.com"],
        subject="T",
        text="x",
    )
    assert sent.refused == {"gone@example.com": "550 utilisateur \ufffdtranger"}


def test_a_refusal_of_several_lines_is_given_back_whole(mailbox: Mailbox) -> None:
    mailbox.refused = {"gone@example.com"}
    mailbox.refusal = b"550-5.1.1 no such user\r\n550 see https://example.com/help"
    answer = "550 5.1.1 no such user\nsee https://example.com/help"
    sent = SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="flows@example.com",
        to=["ops@example.com", "gone@example.com"],
        subject="T",
        text="x",
    )
    assert sent.refused == {"gone@example.com": answer}
    why = f"the server refused every recipient: gone@example.com ({answer})"
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        sending(mailbox, to=["gone@example.com"])


def far_addresses(mailbox: Mailbox, answering: set[str]) -> SmtpClient:
    """A client for which `relay.test` has two addresses; those in `answering`
    reach the mailbox, the others refuse the connection."""

    def resolve(_host: str, _port: int) -> Sequence[IpAddress]:
        return [ipaddress.ip_address("203.0.113.5"), ipaddress.ip_address("203.0.113.6")]

    def connect(address: IpAddress, _port: int, timeout: float) -> socket.socket:
        if str(address) not in answering:
            raise ConnectionRefusedError(f"refused by {address}")
        return socket.create_connection(("127.0.0.1", mailbox.port), timeout=timeout)

    plain = AllowedHosts.parse("relay.test")
    return SmtpClient(Egress.ANY, plain=plain, timeout=5, resolve=resolve, connect=connect)


def test_an_address_that_does_not_answer_gives_way_to_the_next(mailbox: Mailbox) -> None:
    send(far_addresses(mailbox, {"203.0.113.6"}), mailbox.url("relay.test"))
    assert len(mailbox.messages) == 1


def test_when_no_address_answers_the_error_gives_each_failure(mailbox: Mailbox) -> None:
    with pytest.raises(
        SmtpError,
        match=re.escape(
            f"relay.test:{mailbox.port}: no connection "
            "(203.0.113.5: refused by 203.0.113.5; 203.0.113.6: refused by 203.0.113.6)"
        ),
    ):
        send(far_addresses(mailbox, set()), mailbox.url("relay.test"))


def test_the_allowed_hosts_check_the_port_too(mailbox: Mailbox) -> None:
    allowed = AllowedHosts.parse("relay.test:25")
    assert allowed is not None
    with pytest.raises(EgressError, match=re.escape(f"relay.test:{mailbox.port}")):
        send(far(mailbox, allowed=allowed), mailbox.url("relay.test"))
    assert mailbox.commands == []


@pytest.mark.parametrize("offer", ["AUTH LOGIN", "AUTH=LOGIN"])
def test_the_user_of_the_url_logs_in_by_login_when_the_server_offers_it_alone(
    mailbox: Mailbox, offer: str
) -> None:
    mailbox.offers = [offer]
    send(SmtpClient(Egress.ANY, timeout=5), mailbox.url(credentials="bot:secret@"))
    assert mailbox.commands[:3] == ["EHLO", "AUTH", "LOGIN bot secret"]
    assert len(mailbox.messages) == 1


def test_the_mechanisms_of_both_forms_of_the_offer_count(mailbox: Mailbox) -> None:
    mailbox.offers = ["AUTH=LOGIN", "AUTH PLAIN"]
    send(SmtpClient(Egress.ANY, timeout=5), mailbox.url(credentials="bot:secret@"))
    assert mailbox.commands[:3] == ["EHLO", "AUTH", "\0bot\0secret"]


def test_an_extension_whose_name_ends_by_auth_offers_no_mechanism(mailbox: Mailbox) -> None:
    mailbox.offers = ["X-AUTH PLAIN"]
    with pytest.raises(SmtpError, match=r"offers no way to log in that this client knows"):
        send(SmtpClient(Egress.ANY, timeout=5), mailbox.url(credentials="bot:secret@"))


def test_the_url_of_the_server_may_end_with_a_slash(mailbox: Mailbox) -> None:
    send(SmtpClient(Egress.ANY, timeout=5), mailbox.url() + "/")
    assert len(mailbox.messages) == 1


def test_a_login_the_server_refuses_or_does_not_offer_is_an_error_that_shows_no_password(
    mailbox: Mailbox,
) -> None:
    client, url = SmtpClient(Egress.ANY, timeout=5), mailbox.url(credentials="bot:secret@")
    none = "127.0.0.1: the server offers no way to log in that this client knows (PLAIN, LOGIN)"
    with pytest.raises(SmtpError, match=rf"^{re.escape(none)}$"):
        send(client, url)
    mailbox.offers = ["AUTH PLAIN"]
    mailbox.login_refusals = {"AUTH": b"535 bad credentials"}
    with pytest.raises(SmtpError, match=r"^AUTH PLAIN: the server answered 535$"):
        send(client, url)
    mailbox.offers = ["AUTH LOGIN"]
    for step, said in [
        ("AUTH", "AUTH LOGIN"),
        ("USER", "AUTH LOGIN (user)"),
        ("PASSWORD", "AUTH LOGIN (password)"),
    ]:
        mailbox.login_refusals = {step: b"535 bad credentials"}
        why = f"{said}: the server answered 535"
        with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
            send(client, url)
    assert mailbox.messages == []


#: `secret` in base64, the password as LOGIN sends it.
SENT = base64.b64encode(b"secret")


@pytest.mark.parametrize(
    ("answer", "codes"),
    [
        (b"535 5.7.8 bad credentials", "535 5.7.8"),
        (b"535-5.7.8 first\r\n535 5.7.9 last", "535 5.7.9"),
        (b"535 5.7.8", "535 5.7.8"),
        (b"535 5.7.8x", "535"),
        (b"535 9.7.8 x", "535"),
        (b"535 5.123.456 x", "535 5.123.456"),
        (b"535 5.1234.5 x", "535"),
        (b"535 5.1.2345 x", "535"),
        (b"535 no 5.7.8", "535"),
        (b'500 Command unrecognized: "' + SENT + b'"', "500"),
        (b"500 " + SENT, "500"),
    ],
)
@pytest.mark.parametrize(
    "login",
    [("AUTH PLAIN", "AUTH", "AUTH PLAIN"), ("AUTH LOGIN", "PASSWORD", "AUTH LOGIN (password)")],
)
def test_the_error_of_a_login_tells_the_codes_of_the_server_not_its_text(
    mailbox: Mailbox, login: tuple[str, str, str], answer: bytes, codes: str
) -> None:
    offer, step, said = login
    mailbox.offers, mailbox.login_refusals = [offer], {step: answer}
    why = f"{said}: the server answered {codes}"
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        send(SmtpClient(Egress.ANY, timeout=5), mailbox.url(credentials="bot:secret@"))


@pytest.mark.parametrize(("offer", "step"), [("AUTH PLAIN", "AUTH"), ("AUTH LOGIN", "PASSWORD")])
def test_an_answer_to_a_login_without_a_code_is_not_shown(
    mailbox: Mailbox, offer: str, step: str
) -> None:
    mailbox.offers, mailbox.login_refusals = [offer], {step: SENT}
    with pytest.raises(SmtpError, match=r"^127\.0\.0\.1:\d+: not an SMTP answer$") as caught:
        send(SmtpClient(Egress.ANY, timeout=5), mailbox.url(credentials="bot:secret@"))
    assert SENT.decode() not in repr(caught.value.__cause__)


def test_a_password_without_a_user_is_refused_before_any_connection(mailbox: Mailbox) -> None:
    mailbox.offers = ["AUTH PLAIN"]
    why = "the URL of the server has a password but no user"
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        send(SmtpClient(Egress.ANY, timeout=5), mailbox.url(credentials=":secret@"))
    assert mailbox.commands == []


@pytest.mark.parametrize("credentials", ["@", ":@"])
def test_an_empty_user_and_password_log_nothing_in(mailbox: Mailbox, credentials: str) -> None:
    mailbox.offers = ["AUTH PLAIN"]
    send(SmtpClient(Egress.ANY, timeout=5), mailbox.url(credentials=credentials))
    assert "AUTH" not in mailbox.commands
    assert len(mailbox.messages) == 1


def test_a_user_without_a_password_logs_in_with_an_empty_one(mailbox: Mailbox) -> None:
    mailbox.offers = ["AUTH PLAIN"]
    send(SmtpClient(Egress.ANY, timeout=5), mailbox.url(credentials="bot@"))
    assert "\0bot\0" in mailbox.commands


@pytest.mark.parametrize("scheme", ["smtp", "smtps"])
def test_a_server_whose_certificate_has_another_name_gets_nothing(
    mailbox: Mailbox, certificates: tuple[str, ssl.SSLContext], scheme: str
) -> None:
    ca_file, mailbox.tls = certificates
    mailbox.offers, mailbox.implicit_tls = ["STARTTLS"], scheme == "smtps"
    url = mailbox.url("elsewhere.test").replace("smtp://", f"{scheme}://")
    with pytest.raises(SmtpError, match=re.escape("certificate verify failed")):
        send(far(mailbox, ca_file), url)
    assert mailbox.messages == []


@pytest.mark.parametrize(
    "content_type",
    [
        "text/csv\r\nBcc: all@example.com",
        "text/csv; charset=utf-8",
        "csv",
        "",
        f"text/{'x' * 128}",
        f"{'x' * 128}/csv",
    ],
)
def test_an_attachment_type_that_is_not_type_subtype_is_refused_before_any_connection(
    mailbox: Mailbox, content_type: str
) -> None:
    with pytest.raises(
        SmtpError, match=rf"^{re.escape(f'{content_type!r} is not a media type (type/subtype)')}$"
    ):
        SmtpClient(Egress.ANY, timeout=5).send(
            mailbox.url(),
            sender="flows@example.com",
            to=["ops@example.com"],
            subject="T",
            text="x",
            attachments=[Attachment("a.csv", content_type, b"a")],
        )
    assert mailbox.commands == []


@pytest.mark.parametrize("content_type", [f"application/vnd.{'x' * 123}", f"{'x' * 127}/csv"])
def test_a_media_type_has_127_characters_on_each_side_at_most(
    mailbox: Mailbox, content_type: str
) -> None:
    SmtpClient(Egress.ANY, timeout=5).send(
        mailbox.url(),
        sender="flows@example.com",
        to=["ops@example.com"],
        subject="T",
        text="x",
        attachments=[Attachment("a.bin", content_type, b"a")],
    )
    [attached] = list(mailbox.messages[0][2].iter_attachments())
    assert attached.get_content_type() == content_type


def sending(mailbox: Mailbox, **parts: object) -> object:
    """Sends a message to the mailbox: these parts over a plain one."""
    message: dict[str, object] = {
        "sender": "flows@example.com",
        "to": ["ops@example.com"],
        "subject": "T",
        "text": "x",
    }
    return SmtpClient(Egress.ANY, timeout=5).send(mailbox.url(), **{**message, **parts})  # pyright: ignore[reportArgumentType] # each part has the type of its parameter


@pytest.mark.parametrize(
    ("name", "sent"),
    [
        ('x"\r\nBcc: e@example.com', 'x"Bcc: e@example.com'),
        *((f"a{noise}.csv", "a.csv") for noise in NOISE),
        *((f"a{half}.csv", "a.csv") for half in HALF_PAIRS),
    ],
)
def test_an_attachment_name_arrives_without_its_controls_line_breaks_and_half_pairs(
    mailbox: Mailbox, name: str, sent: str
) -> None:
    sending(mailbox, attachments=[Attachment(name, "text/csv", b"a")])
    _, recipients, message = mailbox.messages[0]
    [attached] = list(message.iter_attachments())
    assert attached.get_filename() == sent
    assert recipients == ["ops@example.com"]


@pytest.mark.parametrize("name", ["a b.csv", "a\xa0b.csv", "\U0001f600.csv"])
def test_an_attachment_name_of_printable_characters_goes(mailbox: Mailbox, name: str) -> None:
    sending(mailbox, attachments=[Attachment(name, "text/csv", b"a")])
    [attached] = list(mailbox.messages[0][2].iter_attachments())
    assert attached.get_filename() == name


@pytest.mark.parametrize("content_type", ["multipart/mixed", "message/rfc822", "Multipart/Mixed"])
def test_a_multipart_or_a_message_is_no_type_of_attachment(
    mailbox: Mailbox, content_type: str
) -> None:
    why = f"{content_type!r} is no type of a file: multipart/… and message/… are not"
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        sending(mailbox, attachments=[Attachment("a.eml", content_type, b"a")])
    assert mailbox.commands == []


@pytest.mark.parametrize(
    "content_type", ["multipartx/mixed", "messages/a", "application/message", "xmessage/a"]
)
def test_a_type_near_multipart_or_message_goes(mailbox: Mailbox, content_type: str) -> None:
    sending(mailbox, attachments=[Attachment("a.bin", content_type, b"a")])
    [attached] = list(mailbox.messages[0][2].iter_attachments())
    assert attached.get_content_type() == content_type


@pytest.mark.parametrize("name", ["Acme: Billing", "Acme (x", "J. Smith", "a[b]"])
def test_an_ascii_display_name_with_a_special_character_is_quoted(
    mailbox: Mailbox, name: str
) -> None:
    sending(mailbox, sender=f"{name} <billing@example.com>")
    [address] = mailbox.messages[0][2]["From"].addresses
    assert (address.display_name, address.addr_spec) == (name, "billing@example.com")
    assert f'"{name}" <billing@example.com>'.encode() in mailbox.raw[0]


def test_a_display_name_with_accents_and_a_special_character_arrives_readable(
    mailbox: Mailbox,
) -> None:
    sending(mailbox, sender="Équipe: Données <data@example.com>")
    [address] = mailbox.messages[0][2]["From"].addresses
    assert (address.display_name, address.addr_spec) == ("Équipe: Données", "data@example.com")


@pytest.mark.parametrize(
    ("sender", "name"),
    [
        ('"René" <data@example.com>', "René"),
        ('"Café, Inc" <data@example.com>', "Café, Inc"),
        ('"Ren\\"é" <data@example.com>', 'Ren"é'),
    ],
)
def test_a_quoted_display_name_with_accents_arrives_without_its_quotes(
    mailbox: Mailbox, sender: str, name: str
) -> None:
    sending(mailbox, sender=sender)
    [address] = mailbox.messages[0][2]["From"].addresses
    assert (address.display_name, address.addr_spec) == (name, "data@example.com")


@pytest.mark.parametrize("bye", [None, b"500 no"])
def test_a_message_the_server_took_is_sent_whatever_quit_gets(
    mailbox: Mailbox, bye: bytes | None
) -> None:
    mailbox.bye = bye
    sent = sending(mailbox)
    assert isinstance(sent, SentMessage)
    assert (len(mailbox.messages), mailbox.commands[-1]) == (1, "QUIT")


@pytest.mark.parametrize(
    ("bodies", "types"),
    [
        ({"text": "Le taux a chang\u00e9.\n"}, ["text/plain"]),
        ({"text": "The rate changed.\n"}, ["text/plain"]),
        ({"text": None, "html": "<p>chang\u00e9</p>\n"}, ["text/html"]),
        ({"text": "t\u00e9\n", "html": "<p>h\u00e9</p>\n"}, ["text/plain", "text/html"]),
    ],
)
def test_a_body_goes_in_base64_to_a_server_without_8bitmime(
    mailbox: Mailbox, bodies: dict[str, str | None], types: list[str]
) -> None:
    sending(mailbox, **bodies)
    parts = [part for part in mailbox.messages[0][2].walk() if not part.is_multipart()]
    assert [part.get_content_type() for part in parts] == types
    assert [part["Content-Transfer-Encoding"] for part in parts] == ["base64"] * len(types)
    assert [part.get_content() for part in parts] == [v for v in bodies.values() if v is not None]
    assert mailbox.raw[0].isascii()


@pytest.mark.parametrize("body", ["a", "é\r\nb", "a\rb\n", "a\n\n", "", "a\u2028b"])
def test_a_body_arrives_as_the_flow_wrote_it(mailbox: Mailbox, body: str) -> None:
    sending(mailbox, text=body, html=body)
    sending(mailbox, text=None, html=body)
    parts = [
        part for sent in mailbox.messages for part in sent[2].walk() if not part.is_multipart()
    ]
    assert [part.get_content_type() for part in parts] == ["text/plain", "text/html", "text/html"]
    assert [part.get_content_charset() for part in parts] == ["utf-8"] * 3
    assert [part.get_payload(decode=True) for part in parts] == [body.encode()] * 3


#: An encoded word of `a`, CR, LF, `B`, and the text left of it.
WORD, PLAIN_WORD = "=?utf-8?B?YQ0KQg==?=", "=utf-8?B?YQ0KQg==="


@pytest.mark.parametrize(
    ("written", "read"),
    [
        (WORD, PLAIN_WORD),
        (f"{WORD} {WORD}", f"{PLAIN_WORD} {PLAIN_WORD}"),
        ("=\x00?utf-8?B?YQ0KQg==?=", PLAIN_WORD),
        ("=??utf-8?B?YQ0KQg==?=", PLAIN_WORD),
        ("Rates = ? or ?= x", "Rates = ? or ?= x"),
    ],
)
def test_an_encoded_word_that_a_flow_writes_is_plain_text(
    mailbox: Mailbox, written: str, read: str
) -> None:
    sending(
        mailbox,
        sender=f"{written} <flows@example.com>",
        subject=written,
        attachments=[Attachment(written, "text/csv", b"a")],
    )
    message = mailbox.messages[0][2]
    assert message["From"].addresses[0].display_name == read
    assert message["Subject"] == read
    assert [part.get_filename() for part in message.iter_attachments()] == [read]


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ('"\u00e9 =\\?utf-8?B?YQ0KQg==?="', "\u00e9 =utf-8?B?YQ0KQg==="),
        ('"\\=\\?utf-8?Q?evil=40x.com?="', "=utf-8?Q?evil=40x.com?="),
        ('"=\\??\\?utf-8?Q?x?="', "=utf-8?Q?x?="),
        # A backslash escaped, then a question mark: no start of a word.
        ('"=\\\\?utf-8?Q?x?="', "=\\?utf-8?Q?x?="),
    ],
)
def test_a_quoted_name_holds_no_encoded_word_with_its_question_mark_escaped(
    mailbox: Mailbox, written: str, read: str
) -> None:
    sending(mailbox, sender=f"{written} <flows@example.com>")
    assert mailbox.messages[0][2]["From"].addresses[0].display_name == read


@pytest.mark.parametrize(
    ("subject", "name", "subject_read", "name_read"),
    [
        ("a" + " " * 200 + "b", "a" + " " * 200 + "b", "a b", "a b"),
        ("  a  b  ", "  a  b  ", "a b", "a b"),
        ("X a  b X", "X a  b X", "X a b X", "X a b X"),
        ("", "X: a  b X", "", "X: a b X"),
        ("", "\u00a0a:  b\u00a0", "", "\u00a0a: b\u00a0"),
        ("\u00a0a  b\u00a0", "\u00a0a  b\u00a0", "\u00a0a b\u00a0", "\u00a0a b\u00a0"),
        ("a  \\  b", '"a' + "\\ " * 200 + 'b"', "a \\ b", "a b"),
        ("", '"a' + " " * 200 + '\\\\  b"', "", "a \\ b"),
    ],
)
def test_a_run_of_spaces_of_a_subject_or_a_name_is_one_space(
    mailbox: Mailbox, subject: str, name: str, subject_read: str, name_read: str
) -> None:
    sending(
        mailbox,
        sender=f"{name} <flows@example.com>",
        subject=subject,
        attachments=[Attachment("a  b.csv", "text/csv", b"a")],
    )
    message = mailbox.messages[0][2]
    assert message["From"].addresses[0].display_name == name_read
    assert message["Subject"] == subject_read
    assert [part.get_filename() for part in message.iter_attachments()] == ["a  b.csv"]
    head = mailbox.raw[0].partition(b"\r\n\r\n")[0].split(b"\r\n")
    assert all(line.strip() for line in head)
    assert b"From:  " not in mailbox.raw[0]


NO_TYPE = Attachment("a.txt", "text", b"a")
HOLDER = Attachment("b.eml", "message/rfc822", b"b")


@pytest.mark.parametrize(
    ("parts", "first"),
    [
        ({"to": [], "sender": "no sender"}, "a message has one recipient at least"),
        ({"sender": "no sender", "to": ["no to"]}, "'no sender' is not one address"),
        ({"to": ["no to"], "cc": ["no cc"]}, "'no to' is not one address"),
        ({"cc": ["no cc"], "bcc": ["no bcc"]}, "'no cc' is not one address"),
        ({"bcc": ["no bcc"], "reply_to": "no reply"}, "'no bcc' is not one address"),
        ({"bcc": ["no bcc"], "attachments": [NO_TYPE]}, "'no bcc' is not one address"),
        ({"reply_to": "no reply", "attachments": [NO_TYPE]}, "'no reply' is not one address"),
        ({"attachments": [HOLDER, NO_TYPE]}, "'text' is not a media type"),
        ({"attachments": [HOLDER], "text": None}, "'message/rfc822' is no type of a file"),
    ],
)
def test_of_two_faults_of_a_message_the_error_tells_the_first(
    mailbox: Mailbox, parts: dict[str, object], first: str
) -> None:
    with pytest.raises(SmtpError, match=rf"^{re.escape(first)}"):
        sending(mailbox, **parts)
    assert mailbox.commands == []


def sending_large(mailbox: Mailbox, timeout: float) -> object:
    """Sends a message of about 16 MB once in base64: well over what the system
    holds for a socket."""
    big = Attachment("big.bin", "application/octet-stream", b"a" * 12_000_000)
    return SmtpClient(Egress.ANY, timeout=timeout).send(
        mailbox.url(),
        sender="flows@example.com",
        to=["ops@example.com"],
        subject="T",
        text="x",
        attachments=[big],
    )


def test_a_large_message_goes_to_a_server_that_reads_it_slower_than_the_timeout(
    mailbox: Mailbox,
) -> None:
    mailbox.slowly = True
    # Each MB of the first 5 within the timeout of 1.5 s, the 5 over it; the
    # server reads the rest at once, then answers.
    sending_large(mailbox, timeout=1.5)
    assert len(mailbox.messages) == 1


def test_a_server_that_reads_nothing_of_the_message_fails_the_sending_within_the_timeout(
    mailbox: Mailbox,
) -> None:
    mailbox.stalls = True
    why = f"127.0.0.1:{mailbox.port}: the server read nothing within 750 ms"
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        sending_large(mailbox, timeout=0.75)


def test_a_server_that_closes_the_connection_during_the_message_fails_the_sending(
    mailbox: Mailbox,
) -> None:
    mailbox.drops = True
    why = f"127.0.0.1:{mailbox.port}: Server not connected"
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        sending_large(mailbox, timeout=2)


def test_the_message_id_is_in_the_domain_of_the_sender_and_names_no_machine(
    mailbox: Mailbox,
) -> None:
    sent = sending(mailbox, sender="Robot <robot@example.org>")
    assert isinstance(sent, SentMessage)
    assert re.fullmatch(r"<[0-9a-f-]{36}@example\.org>", sent.message_id)


def test_the_client_says_localhost_after_ehlo_and_never_the_name_of_its_machine(
    mailbox: Mailbox,
) -> None:
    sending(mailbox)
    assert mailbox.hellos == ["localhost"]


def test_a_recipient_named_twice_gets_the_message_once(mailbox: Mailbox) -> None:
    sending(mailbox, to=["ops@example.com"], cc=["Ops <ops@example.com>"], bcc=["ops@example.com"])
    assert mailbox.commands.count("RCPT") == 1
    assert mailbox.messages[0][1] == ["ops@example.com"]


def test_a_refused_recipient_named_twice_is_every_recipient(mailbox: Mailbox) -> None:
    mailbox.refused = {"gone@example.com"}
    why = "the server refused every recipient: gone@example.com (550 no such user)"
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        sending(mailbox, to=["gone@example.com"], cc=["gone@example.com"])
    assert "DATA" not in mailbox.commands


def test_a_header_line_has_998_characters_at_most(mailbox: Mailbox) -> None:
    # A name of one word goes alone on its line, after a space.
    sending(mailbox, sender=f"{'N' * 997} <flows@example.com>")
    why = "the message has a header line over 998 characters"
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        sending(mailbox, sender=f"{'N' * 998} <flows@example.com>")
    assert len(mailbox.messages) == 1
    assert mailbox.commands.count("EHLO") == 1


LONG_FILE = f"{'f' * 1200}.csv"
LONG_ACCENTED_FILE = f"{'é' * 600}.csv"


@pytest.mark.parametrize(
    ("parts", "where", "value"),
    [
        ({"subject": ("mot " * 300).strip()}, "Subject", ("mot " * 300).strip()),
        ({"subject": "x" * 1200}, "Subject", "x" * 1200),
        (
            {"sender": f"{('Nom ' * 300).strip()} <flows@example.com>"},
            "From",
            f"{('Nom ' * 300).strip()} <flows@example.com>",
        ),
        ({"attachments": [Attachment(LONG_FILE, "text/csv", b"a")]}, "file", LONG_FILE),
        (
            {"attachments": [Attachment(LONG_ACCENTED_FILE, "text/csv", b"a")]},
            "file",
            LONG_ACCENTED_FILE,
        ),
    ],
    ids=[
        "subject of words",
        "subject of one word",
        "name of words",
        "file name",
        "accented file name",
    ],
)
def test_a_long_header_is_folded_and_arrives_whole(
    mailbox: Mailbox, parts: dict[str, object], where: str, value: str
) -> None:
    sending(mailbox, **parts)
    kept = mailbox.messages[0][2]
    assert all(len(line) <= 78 for line in mailbox.raw[0].split(b"\r\n\r\n")[0].split(b"\r\n"))
    if where == "file":
        [attached] = list(kept.iter_attachments())
        assert attached.get_filename() == value
    else:
        assert str(kept[where]) == value


def read_by_rfc_2047(raw: bytes, name: str) -> str:
    """A header unfolded and decoded without the email package, whose reader
    would hide what its writer gets wrong: the spaces between two encoded words
    are no text."""
    lines = raw.partition(b"\r\n\r\n")[0].decode().replace("\r\n ", " ").split("\r\n")
    [value] = [line.removeprefix(f"{name}:") for line in lines if line.startswith(f"{name}:")]
    value = re.sub(r"(\?=) +(?==\?)", r"\1", value.strip(" "))

    def decoded(word: re.Match[str]) -> str:
        if word[1] in "bB":
            return base64.b64decode(word[2]).decode()
        return quopri.decodestring(word[2].replace("_", " ")).decode()

    return re.sub(r"=\?utf-8\?([bBqQ])\?([^?]*)\?=", decoded, value)


@pytest.mark.parametrize(
    "text",
    [
        "flow déjà du échoué, déjà : n° été résumé",
        f"Votre document https://example.com/{'a' * 45} est prêt, déjà signé",
        "signé équipe signé été déjà document à",
        "échoué été déjà déjà la n°",
        "\U0001f600 " * 20 + "fin",
    ],
)
def test_a_long_text_with_accents_keeps_each_of_its_spaces(mailbox: Mailbox, text: str) -> None:
    sending(
        mailbox,
        subject=text,
        sender=f'"{text}" <flows@example.com>',
        to=[f'"{text}" <ops@example.com>', "dev@example.com"],
        cc=[f'"{text}" <cc@example.com>'],
        reply_to=f'"{text}" <reply@example.com>',
    )
    raw = mailbox.raw[0]
    assert read_by_rfc_2047(raw, "Subject") == text
    assert read_by_rfc_2047(raw, "From") == f"{text} <flows@example.com>"
    assert read_by_rfc_2047(raw, "To") == f"{text} <ops@example.com>, dev@example.com"
    assert read_by_rfc_2047(raw, "Cc") == f"{text} <cc@example.com>"
    assert read_by_rfc_2047(raw, "Reply-To") == f"{text} <reply@example.com>"


def test_a_header_line_is_counted_in_bytes(mailbox: Mailbox) -> None:
    mailbox.offers = ["SMTPUTF8", "8BITMIME"]
    sending(mailbox, to=[f"{'é' * 492}@example.com"])
    assert len(mailbox.messages) == 1
    with pytest.raises(SmtpError, match=r"^the message has a header line over 998 characters$"):
        sending(mailbox, to=[f"{'é' * 493}@example.com"])


@pytest.mark.parametrize("part", ["sender", "to", "cc", "bcc", "reply_to"])
def test_an_address_with_accents_needs_a_server_that_offers_smtputf8(
    mailbox: Mailbox, part: str
) -> None:
    parts: dict[str, object] = {"sender": "flows@example.com", "to": ["ops@example.com"]}
    parts[part] = "andré@example.com" if part in {"sender", "reply_to"} else ["andré@example.com"]
    why = (
        f"127.0.0.1:{mailbox.port}: an address has non-ASCII characters, and the server "
        "does not offer SMTPUTF8"
    )
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        sending(mailbox, **parts)
    assert mailbox.mails == []


def test_an_address_with_accents_goes_to_a_server_that_offers_smtputf8(mailbox: Mailbox) -> None:
    mailbox.offers = ["SMTPUTF8", "8BITMIME"]
    sending(mailbox, to=["andré@example.com"])
    assert " SMTPUTF8" in mailbox.mails[0]
    assert mailbox.messages[0][1] == ["andré@example.com"]


@pytest.mark.parametrize(
    ("part", "header"),
    [("sender", "From"), ("to", "To"), ("cc", "Cc"), ("bcc", None), ("reply_to", "Reply-To")],
)
def test_an_address_with_accents_in_any_part_goes_whole_with_smtputf8(
    mailbox: Mailbox, part: str, header: str | None
) -> None:
    mailbox.offers = ["SMTPUTF8", "8BITMIME"]
    parts: dict[str, object] = {"sender": "flows@example.com", "to": ["ops@example.com"]}
    parts[part] = "andré@example.com" if part in {"sender", "reply_to"} else ["andré@example.com"]
    sending(mailbox, **parts)
    assert {"SMTPUTF8", "BODY=8BITMIME"} <= set(mailbox.mails[0].upper().split()[2:])
    if header is None:
        assert "andré@example.com" in mailbox.messages[0][1]
    else:
        assert f"\r\n{header}: andré@example.com\r\n".encode() in b"\r\n" + mailbox.raw[0]


def test_a_long_address_goes_whole_on_a_line_of_its_own(mailbox: Mailbox) -> None:
    address = f"{'a' * 90}@example.com"
    sending(mailbox, to=[address])
    assert mailbox.messages[0][1] == [address]
    assert f"\r\nTo:\r\n {address}\r\n".encode() in mailbox.raw[0]


def test_a_quoted_display_name_is_kept_as_written(mailbox: Mailbox) -> None:
    sending(mailbox, sender='"Smith, Bob" <bob@example.com>')
    assert mailbox.raw[0].startswith(b'From: "Smith, Bob" <bob@example.com>\r\n')


def subject_lines(raw: bytes) -> list[bytes]:
    """The lines of the Subject header of a message as sent."""
    lines = raw.partition(b"\r\n\r\n")[0].split(b"\r\n")
    start = next(index for index, line in enumerate(lines) if line.startswith(b"Subject:"))
    end = next(
        (
            index
            for index, line in enumerate(lines[start + 1 :], start + 1)
            if not line.startswith(b" ")
        ),
        len(lines),
    )
    return lines[start:end]


def test_a_header_line_of_78_characters_stays_whole_and_one_more_is_folded(
    mailbox: Mailbox,
) -> None:
    words = " ".join(["mot"] * 17) + "ab"
    sending(mailbox, subject=words)
    sending(mailbox, subject=f"{words}c")
    assert [len(line) for line in subject_lines(mailbox.raw[0])] == [78]
    assert len(subject_lines(mailbox.raw[1])) == 2
    assert all(len(line) <= 78 for line in subject_lines(mailbox.raw[1]))


@pytest.mark.parametrize(
    ("subject", "lines"),
    [
        (
            f"{'a' * 30} {'b' * 30} {'c' * 30}",
            [f"Subject: {'a' * 30} {'b' * 30}", f" {'c' * 30}"],
        ),
        (f"{'a' * 69} c", [f"Subject: {'a' * 69}", " c"]),
        (f"{'a' * 10} {'b' * 59} c", [f"Subject: {'a' * 10}", f" {'b' * 59} c"]),
        (
            f"é{'a' * 37}",
            ["Subject: =?utf-8?B?w6lhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh?="],
        ),
        (
            f"é{'a' * 38}",
            [
                "Subject: =?utf-8?B?w6lhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh?=",
                " =?utf-8?B?YQ==?=",
            ],
        ),
    ],
)
def test_a_subject_is_cut_at_the_last_place_that_fits(
    mailbox: Mailbox, subject: str, lines: list[str]
) -> None:
    sending(mailbox, subject=subject)
    assert subject_lines(mailbox.raw[0]) == [line.encode() for line in lines]


def test_a_line_with_no_space_that_fits_is_folded_before_the_next_one(mailbox: Mailbox) -> None:
    sending(mailbox, sender=f"{'N' * 90} x y <flows@example.com>")
    start = f"From:\r\n {'N' * 90}\r\n x y <flows@example.com>\r\nTo: "
    assert mailbox.raw[0].startswith(start.encode())


def test_a_word_of_77_characters_goes_as_written_and_one_of_78_is_encoded(
    mailbox: Mailbox,
) -> None:
    sending(mailbox, subject=f"a {'x' * 77}")
    sending(mailbox, subject=f"a {'x' * 78}")
    assert f" {'x' * 77}".encode() in subject_lines(mailbox.raw[0])
    assert b"x" * 78 not in mailbox.raw[1]
    assert mailbox.messages[1][2]["Subject"] == f"a {'x' * 78}"


def test_an_ascii_message_asks_for_no_smtputf8(mailbox: Mailbox) -> None:
    sending(mailbox)
    assert [mail.upper() for mail in mailbox.mails] == ["MAIL FROM:<FLOWS@EXAMPLE.COM>"]
