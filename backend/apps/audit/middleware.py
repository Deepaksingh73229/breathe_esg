"""
Audit Middleware.

Captures request metadata (IP, User-Agent) and attaches it to the request
so that views can include it in AuditLog entries.

This is a lightweight middleware that runs on every request.
"""


class AuditMiddleware:
    """
    Middleware that captures client IP and User-Agent for audit logging.

    Attaches `audit_meta` dict to every request containing:
    - ip_address: Client IP (respects X-Forwarded-For for proxies)
    - user_agent: HTTP User-Agent header
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Extract client IP
        x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
        if x_forwarded_for:
            # In production behind a proxy, X-Forwarded-For contains the real client IP
            ip = x_forwarded_for.split(",")[0].strip()
        else:
            ip = request.META.get("REMOTE_ADDR")

        # Extract user agent
        user_agent = request.META.get("HTTP_USER_AGENT", "")

        # Attach to request for views to use
        request.audit_meta = {
            "ip_address": ip,
            "user_agent": user_agent,
        }

        response = self.get_response(request)
        return response
