import time

import jwt
from django.conf import settings


def service_headers(service_name: str = "grading_service") -> dict:
    now = int(time.time())
    token = jwt.encode(
        {
            "sub": f"svc_{service_name}",
            "uid": f"svc_{service_name}",
            "role": "SERVICE",
            "iat": now - 10,
            "exp": now + 300,
        },
        settings.JWT_SIGNING_SECRET,
        algorithm=settings.JWT_ALGORITHM,
    )
    return {"Authorization": f"Bearer {token}", "Accept": "application/json"}