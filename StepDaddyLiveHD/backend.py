import os
import asyncio
import logging
from StepDaddyLiveHD.step_daddy import StepDaddy, Channel
from fastapi import Response, status, FastAPI
from fastapi.responses import JSONResponse, StreamingResponse, FileResponse
from .utils import urlsafe_base64_decode, unwrap_now
from urllib.parse import quote, urlparse
import random
import curl_cffi.requests

fastapi_app = FastAPI()
step_daddy = StepDaddy()
logger = logging.getLogger(__name__)


@fastapi_app.get("/stream/{channel_id}.m3u8")
async def stream(channel_id: str):
    try:
        return Response(
            content=await step_daddy.stream(channel_id),
            media_type="application/vnd.apple.mpegurl",
            headers={
                f"Content-Disposition": f"attachment; filename={channel_id}.m3u8"}
        )
    except IndexError:
        return JSONResponse(content={"error": "Stream not found"}, status_code=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)


@fastapi_app.get("/key/{url}/{host}")
async def key(url: str, host: str):
    try:
        return Response(
            content=await step_daddy.key(url, host),
            media_type="application/octet-stream",
            headers={"Content-Disposition": "attachment; filename=key"}
        )
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)


@fastapi_app.get("/content/{path}/{host}")
async def content(path: str, host: str):
    try:
        host = step_daddy.content_url(host)
        headers = step_daddy._headers(referer=host)
        async with step_daddy._session.stream(
                "GET", step_daddy.content_url(path), headers=headers) as response:
            if response.status_code != 200:
                return JSONResponse(
                    content={
                        "error": f"Upstream status code: {response.status_code}",
                        "url": f"{response.url}",
                        "details": f"{response.text[:200]}"
                    },
                    status_code=response.status_code
                )

            # ----------------------------------------------------------
            # Encoded media segment
            #
            # We need the complete segment because the PNG/WebP
            # structure cannot necessarily be decoded incrementally.
            # ----------------------------------------------------------

            encoded = bytearray()

            async for chunk in response.aiter_content(
                chunk_size= 64 * 1024
            ):
                encoded.extend(chunk)

            try:
                ts = unwrap_now(bytes(encoded))

            except Exception as exc:
                return JSONResponse(
                    content={
                        "error": "Unable to decode media segment",
                        "details": str(exc),
                    },
                    status_code=502,
                )

            # ----------------------------------------------------------
            # Send MPEG-TS downstream
            # ----------------------------------------------------------

            async def ts_stream():
                chunk_size = 64 * 1024

                for offset in range(
                    0,
                    len(ts),
                    chunk_size,
                ):
                    yield ts[offset:offset + chunk_size]

            return StreamingResponse(
                ts_stream(),
                media_type="video/mp2t",
                headers={
                    "Content-Length": str(len(ts)),
                    "Cache-Control": "no-cache",
                },
            )
    except Exception as e:
        return JSONResponse(
            content={
                "error": "An internal server error occurred during content proxying.",
                "details": str(e)
            },
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


async def update_channels():
    while True:
        try:
            await step_daddy.load_channels()
            await asyncio.sleep(random.randint(1700, 2000))
        except asyncio.CancelledError:
            continue
        except Exception as e:
            await asyncio.sleep(30)


def get_channels():
    return step_daddy.channels


def get_channel(channel_id) -> Channel | None:
    if not channel_id or channel_id == "":
        return None
    return next((channel for channel in step_daddy.channels if channel.id == channel_id), None)


@fastapi_app.get("/playlist.m3u8")
def playlist():
    return Response(content=step_daddy.playlist(), media_type="application/vnd.apple.mpegurl", headers={"Content-Disposition": "attachment; filename=playlist.m3u8"})


async def get_schedule():
    return await step_daddy.schedule()


async def update_schedule():
    while True:
        try:
            await step_daddy.load_schedule()
            logger.info("Schedule: %d events", len(step_daddy.events))
            delay = 900
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Schedule refresh failed, retrying in 60s: %s", e)
            delay = 60
        await asyncio.sleep(delay)


@fastapi_app.get("/logo/{logo}")
async def logo(logo: str):
    url = urlsafe_base64_decode(logo)
    file = url.split("/")[-1]
    if not os.path.exists("./logo-cache"):
        os.makedirs("./logo-cache")
    if os.path.exists(f"./logo-cache/{file}"):
        return FileResponse(f"./logo-cache/{file}")
    try:
        response = await step_daddy._session.get(url, headers=step_daddy._headers())
        if response.status_code == 200:
            with open(f"./logo-cache/{file}", "wb") as f:
                f.write(response.content)
            return FileResponse(f"./logo-cache/{file}")
        else:
            return JSONResponse(content={"error": "Logo not found"}, status_code=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
