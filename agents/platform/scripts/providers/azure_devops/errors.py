#!/usr/bin/env python3
"""The statuses whose shared reading is wrong for Azure DevOps Repos.

401 from the REST API is a stored token that expired or was revoked. Nothing
in this broker refreshes an Azure DevOps token: an administrator replaces it
in the Secret. 203 is returned by Azure DevOps Services when a request with
an expired or invalid PAT is redirected to sign-in HTML instead of returning
JSON, so it is treated as an unauthenticated refusal.

400 is where Azure DevOps puts a request whose fields it validated and refused,
such as a pull request from a branch that does not exist or a duplicate active
pull request.
"""

from __future__ import annotations

from ..errors import GUIDANCE, Guidance

HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_NON_AUTHORITATIVE = 203
HTTP_UNPROCESSABLE = 422

TOKEN_REFUSED = Guidance(
    HTTP_UNAUTHORIZED,
    "FORGE_UNAUTHENTICATED",
    "Azure DevOps refused this install's access token: it has expired or been "
    "revoked. Nothing you can do from here will fix it. An administrator "
    "replaces the token in the Secret named by this forge's credentialsRef; "
    "the next call reads the new one, with no restart.",
)

#: What a clone or a push says when git over HTTPS answers 401.
GIT_REFUSED = (
    "Azure DevOps refused the git request with this install's token. The token "
    "has expired or was revoked, or it cannot see this repository. Check the "
    "repository name. If it is correct, an administrator gives the token "
    "access to the repository, or replaces the token in the Secret named by "
    "this forge's credentialsRef."
)

ERROR_OVERRIDES = {
    HTTP_BAD_REQUEST: GUIDANCE[HTTP_UNPROCESSABLE],
    HTTP_UNAUTHORIZED: TOKEN_REFUSED,
    HTTP_NON_AUTHORITATIVE: TOKEN_REFUSED,
}
