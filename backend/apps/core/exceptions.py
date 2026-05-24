"""
Custom exception handling for the Breathe ESG API.

Provides consistent error responses across all endpoints.
This helps the React frontend handle errors predictably.
"""
from rest_framework.views import exception_handler
from rest_framework.response import Response
from rest_framework import status


def custom_exception_handler(exc, context):
    """
    Global exception handler that wraps all DRF errors in a consistent format.

    Response format:
    {
        "error": {
            "code": "validation_error",
            "message": "...",
            "details": { ... }
        }
    }
    """
    response = exception_handler(exc, context)

    if response is not None:
        # Wrap the default DRF error in our standard envelope
        custom_response_data = {
            "error": {
                "code": getattr(exc, "default_code", "api_error"),
                "message": str(exc),
                "details": response.data,
                "status_code": response.status_code,
            }
        }
        response.data = custom_response_data
    else:
        # Unhandled exceptions (500 errors)
        response = Response(
            {
                "error": {
                    "code": "internal_server_error",
                    "message": "An unexpected error occurred.",
                    "details": {},
                    "status_code": status.HTTP_500_INTERNAL_SERVER_ERROR,
                }
            },
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    return response
