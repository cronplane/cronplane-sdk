"""An SMTP client for actions, on the standard library only.

It follows the same rules as the HTTP client: the hosts the step may reach,
public addresses only on a shared worker, and a connection to an address
checked. A message leaves this machine encrypted: `smtps://` (TLS from the
first byte) or `smtp://` with STARTTLS, which the server must offer. In
clear, it goes to this machine only, or to a host the step names in
`network.plain`.
"""

from __future__ import annotations

import smtplib
import socket
import ssl
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid
from urllib.parse import SplitResult, unquote, urlsplit

from ._errors import EgressError, SmtpError
from ._http import Connect, Egress, Resolve, is_public, system_connect, system_resolve
from ._network import AllowedHosts, IpAddress, is_loopback

_PORTS = {"smtp": 587, "smtps": 465}


@dataclass(frozen=True)
class _Server:
    scheme: str
    host: str
    port: int
    user: str | None
    password: str | None


def _server(url: str) -> _Server:
    """`url` split, when it is `smtp://` or `smtps://` with a host."""
    parts: SplitResult = urlsplit(url)
    default = _PORTS.get(parts.scheme)
    if default is None:
        raise SmtpError("the URL of the server starts with smtp:// or smtps://")
    if not parts.hostname:
        raise SmtpError("the URL of the server has no host")
    try:
        port = parts.port or default
    except ValueError as e:
        raise SmtpError(f"{parts.hostname}: {e}") from e
    user = unquote(parts.username) if parts.username is not None else None
    password = unquote(parts.password) if parts.password is not None else None
    return _Server(parts.scheme, parts.hostname, port, user, password)


class _Pinned(smtplib.SMTP):
    """An SMTP session over a socket that already goes to a checked address."""

    def __init__(self, sock: socket.socket, host: str) -> None:
        # The socket keeps the timeout `connect` gave it: smtplib reads its own
        # only to open a socket.
        super().__init__()
        self._pinned = sock
        # STARTTLS checks the certificate against this name, and some Python
        # versions leave it empty when `connect` is a separate call.
        self._host = host

    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        return self._pinned


@dataclass(frozen=True)
class Attachment:
    """A file joined to a message: its name, its media type (`text/csv`) and
    its bytes."""

    name: str
    content_type: str
    content: bytes


@dataclass(frozen=True)
class SentMessage:
    """A message the server took: the recipients it refused, each with its
    answer (`550 no such user`). The others got the message."""

    #: Its `Message-ID` header, `<…@…>`.
    message_id: str
    refused: Mapping[str, str]


@dataclass(frozen=True)
class SmtpClient:
    """Sends messages within the worker's egress rule and the hosts the step
    may reach. Each exchange with the server has a timeout."""

    egress: Egress
    #: The only hosts the step reaches; `None`: any host.
    allowed: AllowedHosts | None = None
    #: The hosts the step reaches in clear, beside this machine.
    plain: AllowedHosts | None = None
    timeout: float = 30.0
    #: CA certificates to trust instead of the system's (a server with its own CA).
    ca_file: str | None = None
    #: The most bytes of a message as sent: 25 MB, what Gmail takes.
    max_size: int = 25_000_000
    resolve: Resolve = field(default=system_resolve, repr=False)
    connect: Connect = field(default=system_connect, repr=False)

    def send(  # noqa: PLR0913 # the parts of a message, each named
        self,
        url: str,
        *,
        sender: str,
        to: Sequence[str],
        subject: str,
        text: str | None = None,
        html: str | None = None,
        cc: Sequence[str] = (),
        bcc: Sequence[str] = (),
        reply_to: str | None = None,
        attachments: Sequence[Attachment] = (),
    ) -> SentMessage:
        """Sends one message through the server at `url`
        (`smtp://user:password@host:587`, `smtps://…:465`; a secret of the
        step). `text` is its body; `html`, an alternative to it."""
        server = _server(url)
        message = _message(
            sender=sender,
            to=to,
            cc=cc,
            reply_to=reply_to,
            subject=subject,
            text=text,
            html=html,
            attachments=attachments,
        )
        envelope_from = _bare(sender)
        envelope_to = [_bare(address) for address in [*to, *cc, *bcc]]
        if reply_to is not None:
            _bare(reply_to)
        size = len(message.as_bytes(policy=message.policy.clone(linesep="\r\n")))
        if size > self.max_size:
            raise SmtpError(
                f"the message is {size} bytes, over the {self.max_size} bytes a message may have"
            )
        addresses = self._checked(server)
        clear = server.scheme == "smtp" and self._clear(server, addresses)
        sock = self._open(addresses, server)
        session = _Pinned(sock, server.host)
        try:
            session.connect(server.host, server.port)
            if server.scheme == "smtp" and not clear:
                session.ehlo()
                if not session.has_extn("starttls"):
                    raise SmtpError(
                        f"{server.host}:{server.port} does not offer STARTTLS: what leaves "
                        "this machine is encrypted, unless the step names the host in "
                        "network.plain"
                    )
                session.starttls(context=ssl.create_default_context(cafile=self.ca_file))
            if server.user is not None:
                session.login(server.user, server.password or "")
            refused = session.send_message(
                message,
                from_addr=envelope_from,
                to_addrs=envelope_to,
            )
        except (OSError, smtplib.SMTPException) as e:
            raise SmtpError(f"{server.host}:{server.port}: {e}") from e
        finally:
            session.close()
        return SentMessage(
            message_id=str(message["Message-ID"]),
            refused={
                address: f"{code} {answer.decode(errors='replace')}"
                for address, (code, answer) in refused.items()
            },
        )

    def _checked(self, server: _Server) -> Sequence[IpAddress]:
        if self.allowed is not None:
            self.allowed.check(server.host, server.port)
        addresses = self.resolve(server.host, server.port)
        if not addresses:
            raise SmtpError(f"{server.host}: the name resolves to no address")
        if self.egress is Egress.PUBLIC:
            for address in addresses:
                if not is_public(address):
                    raise EgressError(
                        f"{server.host} resolves to {address}, not a public address: this "
                        "worker lets its steps reach public addresses only"
                    )
        return addresses

    def _clear(self, server: _Server, addresses: Sequence[IpAddress]) -> bool:
        """Whether the message may go in clear: to this machine, or to a host
        the step names."""
        if all(is_loopback(address) for address in addresses):
            return True
        return self.plain is not None and self.plain.allows(server.host, server.port)

    def _open(self, addresses: Sequence[IpAddress], server: _Server) -> socket.socket:
        failures: list[str] = []
        for address in addresses:
            try:
                sock = self.connect(address, server.port, self.timeout)
            except OSError as e:
                failures.append(f"{address}: {e}")
                continue
            if server.scheme != "smtps":
                return sock
            context = ssl.create_default_context(cafile=self.ca_file)
            try:
                return context.wrap_socket(sock, server_hostname=server.host)
            except OSError as e:
                sock.close()
                raise SmtpError(f"{server.host}: TLS: {e}") from e
        raise SmtpError(f"{server.host}:{server.port}: no connection ({'; '.join(failures)})")


def _message(  # noqa: PLR0913 # the parts of a message, each named
    *,
    sender: str,
    to: Sequence[str],
    cc: Sequence[str],
    reply_to: str | None,
    subject: str,
    text: str | None,
    html: str | None,
    attachments: Sequence[Attachment],
) -> EmailMessage:
    if not to:
        raise SmtpError("a message has one recipient at least")
    message = EmailMessage()
    try:
        message["From"] = sender
        message["To"] = ", ".join(to)
        if cc:
            message["Cc"] = ", ".join(cc)
        if reply_to is not None:
            message["Reply-To"] = reply_to
        message["Subject"] = subject
    except ValueError as e:
        raise SmtpError(f"the message has a header that is not one line: {e}") from e
    message["Date"] = formatdate()
    message["Message-ID"] = make_msgid()
    if text is None:
        if html is None:
            raise SmtpError("a message has a text or an HTML body")
        message.set_content(html, subtype="html")
    else:
        message.set_content(text)
        if html is not None:
            message.add_alternative(html, subtype="html")
    for attachment in attachments:
        maintype, _, subtype = attachment.content_type.partition("/")
        message.add_attachment(
            attachment.content, maintype=maintype, subtype=subtype, filename=attachment.name
        )
    return message


def _bare(item: str) -> str:
    """The address of `Name <a@b>`, for the envelope: a name with accents
    there would need SMTPUTF8, which few servers offer. `item` holds one
    address: `a@b, c@d` or `Smith, Bob <b@c>` would send to a part of it."""
    found = getaddresses([item])
    match found:
        case [(_, address)] if "@" in address:
            return address
        case _:
            raise SmtpError(f"{item!r} is not one address (a@example.com or Name <a@example.com>)")
