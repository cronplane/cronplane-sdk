"""The SMTP client: what it sends, and what it refuses to send in clear."""

from __future__ import annotations

import base64
import contextlib
import email
import email.policy
import ipaddress
import re
import socket
import socketserver
import ssl
import subprocess
import threading
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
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
    commands: list[str] = field(default_factory=list[str])
    #: The name each client gave after EHLO.
    hellos: list[str] = field(default_factory=list[str])
    #: Each MAIL command, whole.
    mails: list[str] = field(default_factory=list[str])
    messages: list[tuple[str, list[str], EmailMessage]] = field(
        default_factory=list[tuple[str, list[str], EmailMessage]]
    )
    #: Each message as the server received it, line ends included.
    raw: list[bytes] = field(default_factory=list[bytes])
    #: Its certificate: STARTTLS goes on in TLS with it, else the server stops.
    tls: ssl.SSLContext | None = None
    #: TLS from the first byte (smtps), with `tls`.
    implicit_tls: bool = False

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
                self.talk()

        def secure(self) -> None:
            assert box.tls is not None
            self.connection = box.tls.wrap_socket(self.connection, server_side=True)
            self.rfile = self.connection.makefile("rb")
            self.wfile = self.connection.makefile("wb", buffering=0)

        def keep(self, sender: str, recipients: list[str]) -> None:
            lines: list[bytes] = []
            while (part := self.rfile.readline()) != b".\r\n":
                lines.append(part)
            raw = b"".join(lines)
            parsed = email.message_from_bytes(raw, policy=email.policy.default)
            assert isinstance(parsed, EmailMessage)
            box.messages.append((sender, recipients, parsed))
            box.raw.append(raw)

        def talk(self) -> None:
            self.say("220 local")
            sender, recipients = "", list[str]()
            while line := self.rfile.readline().decode(errors="replace").rstrip("\r\n"):
                verb = line.split(" ")[0].upper()
                box.commands.append(verb)
                if verb == "EHLO":
                    box.hellos.append(line.partition(" ")[2])
                    self.say("250-local")
                    for extension in box.offers:
                        self.say(f"250-{extension}")
                    self.say("250 HELP")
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
                elif verb == "QUIT":
                    self.say("221 bye")
                    return
                elif verb == "AUTH":
                    box.commands.append(base64.b64decode(line.split(" ")[2]).decode())
                    self.say("235 ok")

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Session)
    # A client that never closes its connection must not hold the test.
    server.daemon_threads = True
    server.block_on_close = False
    box.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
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
    assert message["Date"]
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


@pytest.mark.parametrize(
    ("url", "why"),
    [
        ("http://127.0.0.1", r"^the URL of the server starts with smtp:// or smtps://$"),
        ("smtp://", r"^the URL of the server has no host$"),
        ("smtp://127.0.0.1:port", r"^127\.0\.0\.1: "),
    ],
)
def test_the_url_of_the_server_is_smtp_or_smtps_with_a_host(url: str, why: str) -> None:
    with pytest.raises(SmtpError, match=why):
        send(SmtpClient(Egress.ANY), url)


def test_a_message_has_a_recipient_and_headers_of_one_line(mailbox: Mailbox) -> None:
    client = SmtpClient(Egress.ANY, timeout=5)
    with pytest.raises(SmtpError, match=r"^a message has one recipient at least$"):
        client.send(mailbox.url(), sender="a@example.com", to=[], subject="x", text="y")
    with pytest.raises(SmtpError, match=re.escape("a header that is not one line")):
        send(client, mailbox.url(), subject="Rates\nBcc: all@example.com")
    assert mailbox.commands == []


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
    monkeypatch.setattr(
        "cronplane_actions._smtp.formatdate", lambda: "Thu, 10 Dec 2026 09:00:00 -0000"
    )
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
        SmtpError, match=re.escape(f"the message is {size} bytes, over the {size - 1} bytes")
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
        "group:a@example.com",
        "Ops <group:a@example.com>",
        "a@example.com:",
        "a@[IPv6:2001:db8::1]",
        "a\\b@example.com",
        "Ops <a@example.com\\>",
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
    "name",
    [
        'x"\r\nBcc: e@example.com',
        "a\x00.csv",
        "a\t.csv",
        "a\x1f.csv",
        "a\x7f.csv",
        "a\x9f.csv",
        "\ud800.csv",
        "a\udc00.csv",
    ],
)
def test_an_attachment_name_with_a_control_character_or_a_lone_surrogate_is_refused(
    mailbox: Mailbox, name: str
) -> None:
    why = f"{name!r} is not a file name: it has a control character or an unpaired surrogate"
    with pytest.raises(SmtpError, match=rf"^{re.escape(why)}$"):
        sending(mailbox, attachments=[Attachment(name, "text/csv", b"a")])
    assert mailbox.commands == []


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
