"""Model discovery endpoints (/v1/models)."""

import hashlib
import time
import orjson
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from app.platform.auth.middleware import verify_api_key
from app.control.model import aliases as model_aliases
from app.control.model import registry as model_registry
from app.control.model.spec import ModelSpec

from . import router_support as support
from .router_support import _TAG_MODELS, _codex_model_catalog, _standard_model_entry

router = APIRouter()


@router.get("/models", tags=[_TAG_MODELS], dependencies=[Depends(verify_api_key)])
async def list_models(
    request: Request,
    client_version: str | None = Query(default=None),
):
    pools = await support._available_pools(request)
    created = int(time.time())
    virtual_models = [
        (
            resolved.requested_model,
            resolved.spec,
            resolved.requested_model,
        )
        for resolved in model_aliases.list_virtual_models(
            available_pools=pools,
            is_available=support._model_available_for_pools,
        )
    ]
    models = [
        (spec.model_name, spec, spec.public_name)
        for spec in model_registry.list_enabled()
        if support._model_available_for_pools(spec, pools)
    ]
    entries: list[tuple[str, ModelSpec, str]] = []
    seen: set[str] = set()
    for entry in (*virtual_models, *models):
        if entry[0] in seen:
            continue
        seen.add(entry[0])
        entries.append(entry)

    if isinstance(client_version, str) and client_version.strip():
        body = orjson.dumps(_codex_model_catalog(entries))
        etag = '"' + hashlib.sha256(body).hexdigest() + '"'
        headers = {"ETag": etag}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return Response(content=body, media_type="application/json", headers=headers)

    data = []
    for model_id, spec, public_name in entries:
        virtual = model_id != spec.model_name
        supported_in_api = (
            model_aliases.alias_supported_in_api(model_id)
            if virtual
            else spec.supported_in_api
        )
        data.append(
            _standard_model_entry(
                model_id=model_id,
                public_name=public_name,
                created=created,
                supported_in_api=bool(supported_in_api),
                availability_note=spec.availability_note,
                virtual=virtual,
                resolved_model=spec.model_name if virtual else None,
            )
        )
    return JSONResponse({"object": "list", "data": data})


@router.get(
    "/models/{model_id}", tags=[_TAG_MODELS], dependencies=[Depends(verify_api_key)]
)
async def get_model_endpoint(model_id: str, request: Request):
    resolved = await support._resolve_model_for_request(
        model_id, request, require_api=False
    )
    if resolved is None:
        return JSONResponse(
            {
                "error": {
                    "message": f"Model {model_id!r} not found",
                    "type": "invalid_request_error",
                }
            },
            status_code=404,
        )
    supported_in_api = (
        model_aliases.alias_supported_in_api(resolved.requested_model)
        if resolved.is_virtual
        else resolved.spec.supported_in_api
    )
    payload = {
            "id": resolved.requested_model,
            "object": "model",
            "created": int(time.time()),
            "owned_by": "xai",
            "name": resolved.requested_model if resolved.is_virtual else resolved.spec.public_name,
            "supported_in_api": bool(supported_in_api),
        }
    if resolved.is_virtual:
        payload["virtual"] = True
        payload["resolved_model"] = resolved.model
    if not supported_in_api and resolved.spec.availability_note:
        payload["availability_note"] = resolved.spec.availability_note
    return JSONResponse(payload)
