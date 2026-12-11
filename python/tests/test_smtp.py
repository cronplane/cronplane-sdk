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
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from email.message import EmailMessage

import pytest

from cronplane_actions import (
    AllowedHosts,
    Attachment,
    Egress,
    EgressError,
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


def test_a_refusal_of_the_server_is_an_error(mailbox: Mailbox) -> None:
    mailbox.refused = {"ops@example.com", "dev@example.com"}
    with pytest.raises(SmtpError, match=re.escape("no such user")):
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
    with pytest.raises(SmtpError, match=re.escape("a header that is not one line")):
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
    monkeypatch.setattr("cronplane_actions._smtp.make_msgid", lambda: "<1@flows.example.com>")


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
    "item", ["ops@example.com, dev@example.com", "Smith, Bob <bob@example.com>", "ops", ""]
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
