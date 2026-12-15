import secrets

from fastapi import Header, HTTPException, Request, status


async def require_internal_api_key(request: Request, x_internal_api_key: str = Header(default="")) -> None:
    settings = request.app.state.settings
    if not secrets.compare_digest(x_internal_api_key, settings.internal_api_key):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid internal API key")

    if not settings.closed_beta_enabled:
        return
    if request.method == "GET":
        if request.scope["route"].path == "/bot/tariffs":
            return
        ids = request.query_params.getlist("telegram_id")
        raw = ids[0] if len(ids) == 1 else None
        actor = int(raw) if raw and raw.isascii() and raw.isdecimal() and len(raw) <= 19 else None
    else:
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            body = None
        actor = body.get("telegram_id") if isinstance(body, dict) else None
    if type(actor) is not int or actor not in settings.beta_telegram_ids:
        raise HTTPException(status_code=403, detail="Closed beta")


async def require_admin_token(request: Request, x_admin_token: str = Header(default="")) -> None:
    settings = request.app.state.settings
    if not secrets.compare_digest(x_admin_token, settings.admin_api_token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid admin token")
