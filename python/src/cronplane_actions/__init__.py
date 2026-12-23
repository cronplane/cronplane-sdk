"""Write Cronplane actions in Python.

```python
from cronplane_actions import Action

action = Action.from_environment()
token = action.http.post_json(action.inputs.string("url"), {"name": "x"}).json()
action.mask(token_value)
action.outputs.set("id", 42)
```
"""

from ._action import MAX_OUTPUT_BYTES, Action, Inputs, Network, Outputs, Scalar
from ._errors import (
    ActionError,
    EgressError,
    HttpConnectionError,
    HttpError,
    InputError,
    OutputError,
    RejectedError,
    S3Error,
    SchemaError,
    SecretError,
    SmtpError,
    StateError,
    StreamError,
    VersionError,
)
from ._http import Download, Egress, HttpClient, Response, SavedFile, is_public
from ._http_auth import HttpAuth, HttpCredential, clean_secret, http_credential
from ._http_inputs import SET_ELSEWHERE, http_headers, http_url
from ._http_retry import HttpAttempts, HttpClock, HttpRetries
from ._json import JsonValue
from ._mapping import DocumentMapping
from ._mapping_tree import (
    DocumentMappingError,
    Kept,
    LeafValue,
    MappingCode,
    MappingLeaf,
    MappingNode,
    MappingProblem,
    MappingRun,
    Refuses,
    Rejected,
    as_text,
)
from ._network import AllowedHosts
from ._resolution import DocumentElement, DocumentFile, Rejection, Resolution, ResolutionError
from ._s3 import S3Bucket, S3Client, S3Object
from ._s3_inputs import s3_client
from ._s3_signing import S3Credentials
from ._schema import Problem, RecordSchema
from ._smtp import Attachment, SentMessage, SmtpClient
from ._state import MAX_STATE_BYTES, State
from ._streams import StreamReader, Streams, StreamWriter
from ._version import REQUIRES_CRONPLANE

__all__ = [
    "MAX_OUTPUT_BYTES",
    "MAX_STATE_BYTES",
    "REQUIRES_CRONPLANE",
    "SET_ELSEWHERE",
    "Action",
    "ActionError",
    "AllowedHosts",
    "Attachment",
    "DocumentElement",
    "DocumentFile",
    "DocumentMapping",
    "DocumentMappingError",
    "Download",
    "Egress",
    "EgressError",
    "HttpAttempts",
    "HttpAuth",
    "HttpClient",
    "HttpClock",
    "HttpConnectionError",
    "HttpCredential",
    "HttpError",
    "HttpRetries",
    "InputError",
    "Inputs",
    "JsonValue",
    "Kept",
    "LeafValue",
    "MappingCode",
    "MappingLeaf",
    "MappingNode",
    "MappingProblem",
    "MappingRun",
    "Network",
    "OutputError",
    "Outputs",
    "Problem",
    "RecordSchema",
    "Refuses",
    "Rejected",
    "RejectedError",
    "Rejection",
    "Resolution",
    "ResolutionError",
    "Response",
    "S3Bucket",
    "S3Client",
    "S3Credentials",
    "S3Error",
    "S3Object",
    "SavedFile",
    "Scalar",
    "SchemaError",
    "SecretError",
    "SentMessage",
    "SmtpClient",
    "SmtpError",
    "State",
    "StateError",
    "StreamError",
    "StreamReader",
    "StreamWriter",
    "Streams",
    "VersionError",
    "as_text",
    "clean_secret",
    "http_credential",
    "http_headers",
    "http_url",
    "is_public",
    "s3_client",
]
