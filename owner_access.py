"""Origin-side identity verification and single-use tool approvals."""
import json
import re
import secrets
import threading
import time

import jwt


class OwnerAccess:
    def __init__(self, issuer, audience, subject):
        if not re.fullmatch(r"https://[a-z0-9-]+\.cloudflareaccess\.com", issuer) or not audience or not subject:
            raise ValueError("Configure the Access team issuer, application audience and owner's subject")
        self.issuer = issuer
        self.audience = audience
        self.subject = subject
        self.keys = jwt.PyJWKClient(issuer + "/cdn-cgi/access/certs", timeout=5)

    def allows(self, assertion):
        if not assertion:
            return False
        try:
            key = self.keys.get_signing_key_from_jwt(assertion)
            claims = jwt.decode(assertion, key.key, algorithms=["RS256"], audience=self.audience,
                                issuer=self.issuer, options={"require": ["iat", "exp", "sub", "aud", "iss"]})
            return claims["sub"] == self.subject
        except jwt.PyJWTError:
            return False


class PendingActions:
    """One owner, one server process. Restart invalidates outstanding approvals."""
    def __init__(self):
        self.items = {}
        self.lock = threading.Lock()

    def propose(self, tool, params):
        payload = json.dumps(params, ensure_ascii=True, allow_nan=False)
        if len(payload) > 16000:
            return "Tool arguments exceed the confirmation limit."
        with self.lock:
            now = time.monotonic()
            self.items = {k: v for k, v in self.items.items() if v[0] > now}
            if len(self.items) >= 32:
                return "Too many pending actions. Wait for an earlier action to expire."
            code = secrets.token_urlsafe(18)
            self.items[code] = (now + 120, tool, payload)
        return f"Review {tool} with arguments {payload}\nTo run it once, reply /approve {code} within 120 seconds."

    def consume(self, code):
        with self.lock:
            item = self.items.pop(code, None)
        if item and item[0] > time.monotonic():
            return item[1], json.loads(item[2])
        return None
