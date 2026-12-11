import re


_PAYMENT_PATH = re.compile(
    r"^/api/(?:payments(?:/|$)|ops/(?:payments(?:/|$)|referrals/\d+/create-payment(?:/|$)))"
)
_BODY = b'{"detail":"Payment ingress is disabled during the rehearsal."}'


def block_rehearsal_payment_ingress(application):
    def guarded_application(environ, start_response):
        if _PAYMENT_PATH.match(environ.get("PATH_INFO", "")):
            start_response(
                "403 Forbidden",
                [("Content-Type", "application/json"), ("Content-Length", str(len(_BODY)))],
            )
            return [] if environ.get("REQUEST_METHOD") == "HEAD" else [_BODY]
        return application(environ, start_response)

    return guarded_application
