from fastapi import APIRouter

from . import admin, console, devices, media, oauth, social, tasks, telemetry, webhooks

api_v1 = APIRouter(prefix="/api/v1")
api_v1.include_router(devices.router)
api_v1.include_router(tasks.router)
api_v1.include_router(telemetry.router)
api_v1.include_router(console.router)
api_v1.include_router(social.router)
# Must precede media: its catch-all {object_key:path} would otherwise shadow
# the concrete /social/* routes.
api_v1.include_router(media.router)
api_v1.include_router(oauth.router)
api_v1.include_router(webhooks.router)
api_v1.include_router(admin.router)

__all__ = ["api_v1"]
