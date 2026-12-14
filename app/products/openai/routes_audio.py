"""Console audio endpoints (/v1/tts, /v1/audio/*, /v1/stt)."""

from fastapi import APIRouter, Depends, Request, WebSocket
from app.platform.auth.middleware import verify_api_key

from .router_support import _TAG_AUDIO

router = APIRouter()


@router.post("/tts", tags=[_TAG_AUDIO], dependencies=[Depends(verify_api_key)])
async def text_to_speech(request: Request):
    from .audio import speech

    return await speech(request)


@router.get("/tts/voices", tags=[_TAG_AUDIO], dependencies=[Depends(verify_api_key)])
async def tts_voices(request: Request):
    from .audio import voices

    return await voices(request)


@router.get(
    "/tts/voices/{voice_id}", tags=[_TAG_AUDIO], dependencies=[Depends(verify_api_key)]
)
async def tts_voice(request: Request, voice_id: str):
    from .audio import voices

    return await voices(request, voice_id=voice_id)


@router.post(
    "/audio/speech", tags=[_TAG_AUDIO], dependencies=[Depends(verify_api_key)]
)
async def audio_speech(request: Request):
    from .audio import speech

    return await speech(request)


@router.post(
    "/audio/tasks", tags=[_TAG_AUDIO], dependencies=[Depends(verify_api_key)]
)
async def audio_task(request: Request):
    from .audio import speech

    return await speech(request)


@router.post(
    "/audio/transcriptions", tags=[_TAG_AUDIO], dependencies=[Depends(verify_api_key)]
)
async def audio_transcriptions(request: Request):
    from .audio import transcriptions

    return await transcriptions(request)


@router.post("/stt", tags=[_TAG_AUDIO], dependencies=[Depends(verify_api_key)])
async def speech_to_text(request: Request):
    from .audio import transcriptions

    return await transcriptions(request)


@router.websocket("/realtime")
async def realtime_websocket(websocket: WebSocket):
    from .audio import websocket_proxy

    await websocket_proxy(websocket, path="/realtime")


@router.websocket("/stt")
async def stt_websocket(websocket: WebSocket):
    from .audio import websocket_proxy

    await websocket_proxy(websocket, path="/stt")
