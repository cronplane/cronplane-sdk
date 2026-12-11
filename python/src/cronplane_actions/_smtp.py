"""An SMTP client for actions, on the standard library only.

It follows the same rules as the HTTP client: the hosts the step may reach,
public addresses only on a shared worker, and a connection to an address
checked. A message leaves this machine encrypted: `smtps://` (TLS from the
first byte) or `smtp://` with STARTTLS, which the server must offer. In
clear, it goes to this machine only, or to a host the step names in
`network.plain`.
"""

from __future__ import annotations

import contextlib
import re
import smtplib
import socket
import ssl
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from email.message import EmailMessage
from email.policy import default
from email.utils import formatdate
from typing import BinaryIO
from urllib.parse import SplitResult, unquote, urlsplit
from uuid import uuid4

from ._errors import EgressError, SmtpError
from ._http import Connect, Egress, Resolve, is_public, system_connect, system_resolve
from ._network import AllowedHosts, IpAddress, is_loopback

_PORTS = {"smtp": 587, "smtps": 465}
# The most characters of a line, without its CRLF (RFC 5322 §2.1.1).
_MAX_LINE = 998
# The bytes sent at a time: the timeout runs for each, so a slow link only fails when it stops.
_SENT_PIECE = 65_536
# The most lines of an answer: a server that never ends one fills no memory.
_ANSWER_LINES = 100
# The most bytes of a line of an answer, its CRLF included: the limit of smtplib and of the
# TypeScript library, over the 512 of RFC 5321 §4.5.3.1.5.
_ANSWER_LINE = 8192
# `type/subtype`, each a restricted name of RFC 6838: 127 characters at most.
_MEDIA_TYPE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}"
)

# What a subject, a display name or a file name loses: a control character
# of C0, DEL or C1, or a line break (`str.splitlines` cuts at U+2028, U+2029).
_NOISE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
# What starts an encoded word (RFC 2047): its `?` goes too. The email package
# decodes one, and finds there the line breaks that `_NOISE` did not see.
_WORD_START = re.compile(r"=\?+")
# The same in a display name, whose quoted form may escape the `?`.
_NAME_WORD_START = re.compile(r"=(?:\\?\?)+")
# A run of spaces of a subject, and of a display name, whose quoted form may
# escape them: a header folded inside a long one has a line of spaces alone,
# which RFC 5322 §3.2.2 forbids.
_SPACES = re.compile(r" {2,}")
_NAME_SPACES = re.compile(r" (?:\\? )+")
# One address, alone or after a display name, plain or quoted: the grammar of
# the TypeScript library too. A comma, a semicolon or a parenthesis in it would
# make a mail reader see two addresses, or a comment; a colon, a group: smtplib
# sends `group:a@b` to `a@b`. `\s` is not the same set in Python and JavaScript:
# U+FEFF is named, and every control character.
# An encoded word in it would be read as another address; a backslash escapes
# the character after it, the `>` of the header too.
_ADDRESS = (
    r'(?!\S*=\?)[^\s<>@,;:()"\\\x00-\x1f\x7f-\x9f\ufeff]+@[^\s<>@,;:()"\\\x00-\x1f\x7f-\x9f\ufeff]+'
)
_ITEM = re.compile(
    rf"(?P<alone>{_ADDRESS})"
    r'|(?P<name>[^"<>@,;\\]*|[ \t]*"(?:[^"\\]|\\[\s\S])*"[ \t]*)'
    rf"<(?P<address>{_ADDRESS})>"
)
# What RFC 5322 keeps out of a plain display name: `Acme: Billing` would
# read as a group, `Acme (x` as a comment.
_SPECIALS = re.compile(r'[()<>\[\]:;@\\,."]')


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


class _OverLong(Exception):
    """An answer over `_ANSWER_LINES` lines or with a line over `_ANSWER_LINE` bytes."""


class _Answer:
    """The lines the server writes, `left` more at most in the answer read."""

    def __init__(self, file: BinaryIO) -> None:
        self._file = file
        self.left = _ANSWER_LINES

    def readline(self, _size: int = -1) -> bytes:
        """The next line, read up to `_ANSWER_LINE` bytes whatever size smtplib asks."""
        if self.left == 0:
            raise _OverLong(f"over {_ANSWER_LINES} lines")
        self.left -= 1
        line = self._file.readline(_ANSWER_LINE + 1)
        if len(line) > _ANSWER_LINE:
            raise _OverLong(f"a line over {_ANSWER_LINE} bytes")
        return line

    def close(self) -> None:
        self._file.close()


class _Pinned(smtplib.SMTP):
    """An SMTP session over a socket that already goes to a checked address."""

    def __init__(self, sock: socket.socket, host: str) -> None:
        # The socket keeps the timeout `connect` gave it: smtplib reads its own
        # only to open a socket.
        # Without a name, smtplib says the name of this machine after EHLO.
        super().__init__(local_hostname="localhost")
        self._pinned = sock
        # STARTTLS checks the certificate against this name: Python before 3.14
        # sets it only in `__init__`.
        self._host = host

    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        return self._pinned

    def getreply(self) -> tuple[int, bytes]:
        """Returns the answer of the server as smtplib reads it, in
        `_ANSWER_LINES` lines at most."""
        if self.file is None:
            if self.sock is None:
                raise smtplib.SMTPServerDisconnected("please run connect() first")
            self.file = _Answer(self.sock.makefile("rb"))
        self.file.left = _ANSWER_LINES
        try:
            return super().getreply()
        except _OverLong as e:
            raise smtplib.SMTPServerDisconnected(f"not an SMTP answer: {e}") from None

    def send(self, s: bytes | str) -> None:  # pyright: ignore[reportIncompatibleMethodOverride] # smtplib sends bytes or str
        """Sends `s` a piece at a time, each taken by the server within the timeout."""
        for start in range(0, len(s), _SENT_PIECE):
            try:
                super().send(s[start : start + _SENT_PIECE])
            except smtplib.SMTPServerDisconnected as e:
                if not isinstance(e.__context__, TimeoutError):
                    raise
                waited = round((self._pinned.gettimeout() or 0) * 1000)
                raise smtplib.SMTPServerDisconnected(
                    f"the server read nothing within {waited} ms"
                ) from e.__context__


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
        sender, reply_to = _named(sender), None if reply_to is None else _named(reply_to)
        to, cc, bcc = [*map(_named, to)], [*map(_named, cc)], [*map(_named, bcc)]
        attachments = [replace(each, name=_clean(each.name)) for each in attachments]
        if not to:
            raise SmtpError("a message has one recipient at least")
        _check(
            [sender, *to, *cc, *bcc, *([] if reply_to is None else [reply_to])],
            [each.content_type for each in attachments],
        )
        if text is None and html is None:
            raise SmtpError("a message has a text or an HTML body")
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
        # Once each: a refusal counted twice would hide that every one was refused.
        envelope_to = list(dict.fromkeys(_bare(address) for address in [*to, *cc, *bcc]))
        addresses = [envelope_from, *envelope_to]
        if reply_to is not None:
            addresses.append(_bare(reply_to))
        international = not all(address.isascii() for address in addresses)
        # The bytes checked are the bytes sent: SMTPUTF8 keeps every header as written.
        sent = message.as_bytes(policy=default.clone(linesep="\r\n", utf8=international))
        # A name of one long word cannot be folded.
        if any(len(line) > _MAX_LINE for line in sent.partition(b"\r\n\r\n")[0].split(b"\r\n")):
            raise SmtpError(f"the message has a header line over {_MAX_LINE} characters")
        if len(sent) > self.max_size:
            raise SmtpError(
                f"the message is {len(sent)} bytes, over the {self.max_size} bytes "
                "a message may have"
            )
        reachable = self._checked(server)
        clear = server.scheme == "smtp" and self._clear(server, reachable)
        sock = self._open(reachable, server)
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
            session.ehlo_or_helo_if_needed()
            if international and not session.has_extn("smtputf8"):
                raise SmtpError(
                    f"{server.host}:{server.port}: an address has non-ASCII characters, and "
                    "the server does not offer SMTPUTF8"
                )
            refused = session.sendmail(
                envelope_from,
                envelope_to,
                sent,
                mail_options=["SMTPUTF8", "BODY=8BITMIME"] if international else [],
            )
            # The server has the message: a failed QUIT must not make a retry send it twice.
            # SMTPException is an OSError.
            with contextlib.suppress(OSError):
                session.quit()
        except smtplib.SMTPRecipientsRefused as e:
            each = ", ".join(
                f"{address} ({answer})" for address, answer in _answers(e.recipients).items()
            )
            raise SmtpError(f"the server refused every recipient: {each}") from e
        except (OSError, smtplib.SMTPException) as e:
            raise SmtpError(f"{server.host}:{server.port}: {e}") from e
        finally:
            session.close()
        return SentMessage(
            message_id=str(message["Message-ID"]),
            refused=_answers(refused),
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
    message = EmailMessage()
    message["From"] = _header(sender)
    message["To"] = ", ".join(map(_header, to))
    if cc:
        message["Cc"] = ", ".join(map(_header, cc))
    if reply_to is not None:
        message["Reply-To"] = _header(reply_to)
    message["Subject"] = _SPACES.sub(" ", _plain(_whole(subject))).strip(" ")
    message["Date"] = formatdate()
    # The domain of the sender: make_msgid gives the name of this machine.
    message["Message-ID"] = f"<{uuid4()}@{_bare(sender).rpartition('@')[2]}>"
    # In base64, as the TypeScript library: a server without 8BITMIME takes ASCII only.
    if text is not None:
        message.set_content(_whole(text), cte="base64")
    if html is not None:
        if text is None:
            message.set_content(_whole(html), subtype="html", cte="base64")
        else:
            message.add_alternative(_whole(html), subtype="html", cte="base64")
    for attachment in attachments:
        maintype, _, subtype = attachment.content_type.partition("/")
        message.add_attachment(
            attachment.content, maintype=maintype, subtype=subtype, filename=attachment.name
        )
    return message


def _check(addresses: Sequence[str], types: Sequence[str]) -> None:
    """Refuses an address that is not one, then a type of attachment that would
    break the message: the order of the TypeScript library."""
    for item in addresses:
        _item(item)
    for each in types:
        if _MEDIA_TYPE.fullmatch(each) is None:
            raise SmtpError(f"{each!r} is not a media type (type/subtype)")
    for each in types:
        # RFC 2046: these hold parts of their own, never a file in base64.
        if each.lower().startswith(("multipart/", "message/")):
            raise SmtpError(f"{each!r} is no type of a file: multipart/… and message/… are not")


def _answers(refused: Mapping[str, tuple[int, bytes]]) -> dict[str, str]:
    """The answer to each refused recipient, as the server wrote it."""
    return {
        address: f"{code} {answer.decode(errors='replace')}"
        for address, (code, answer) in refused.items()
    }


def _whole(text: str, errors: str = "replace") -> str:
    """`text` with each half of a UTF-16 pair as U+FFFD, what JavaScript sends,
    or left out with `errors="ignore"`."""
    return text.encode("utf-16", "surrogatepass").decode("utf-16", errors)


def _clean(name: str) -> str:
    """`name` without what a name never holds: noise and halves of pairs."""
    # Halves first: a dropped control between two of them would join them.
    return _plain(_whole(name, "ignore"))


def _plain(text: str) -> str:
    """`text` without noise nor the start of an encoded word."""
    return _WORD_START.sub("=", _NOISE.sub("", text))


def _named(item: str) -> str:
    """`item` with its display name clean. The address after the last `<`
    stays as written: a character left out of it would name another mailbox."""
    name, bracket, address = item.rpartition("<")
    name = _NAME_WORD_START.sub("=", _clean(name))
    return f"{_NAME_SPACES.sub(' ', name).lstrip(' ')}{bracket}{address}"


def _item(item: str) -> re.Match[str]:
    """`item` read: one address, alone or after a display name."""
    # Half of a UTF-16 pair would change the address it stands in.
    found = _ITEM.fullmatch(item) if _whole(item) == item else None
    if found is None:
        raise SmtpError(f"{item!r} is not one address (a@example.com or Name <a@example.com>)")
    return found


def _bare(item: str) -> str:
    """The address of `Name <a@b>`, for the envelope: a name with accents
    there would need SMTPUTF8, which few servers offer. `item` holds one
    address: `a@b, c@d` or `Smith, Bob <b@c>` would send to a part of it."""
    found = _item(item)
    return found["alone"] or found["address"]


def _header(item: str) -> str:
    """`item` for a header: as written, its display name quoted when it has
    a special character. A plain name has no quote nor backslash to escape."""
    found = _item(item)
    name = (found["name"] or "").strip(" ")
    if name.startswith('"') or _SPECIALS.search(name) is None:
        return item
    return f'"{name}" <{found["address"]}>'
