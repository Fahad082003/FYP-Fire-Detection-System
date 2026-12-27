"""Server-rendered pages, the live event stream (SSE) and the MJPEG camera relay."""
import asyncio
import base64
import json
import logging
import urllib.request
from datetime import timedelta
from urllib.parse import urlsplit

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login as auth_login, logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.contrib.staticfiles import finders
from django.http import FileResponse, HttpResponse, HttpResponseForbidden, StreamingHttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from rest_framework.utils.encoders import JSONEncoder

from . import ai_client, events, notifications, services
from .api import AnalyzeThrottle, LoginThrottle
from .forms import CameraForm, LoginForm, ReportForm, SensorForm, SprinklerForm, existing_zones
from .models import (CameraFeed, CameraStatus, FeedType, IncidentLog, IncidentLogType, SensorNode, SensorType, SmartSprinkler, SprinklerMode,
                     StreamFormat)
from .rules import mask_credentials
from .security import is_operator

log = logging.getLogger("sentinel")


# ---------------------------------------------------------------- sign in / out
def login(request):
    if request.user.is_authenticated:
        return redirect("dashboard")
    form = LoginForm(request.POST or None)
    error = None
    if request.method == "POST":
        if not LoginThrottle().allow_request(request, None):
            error = "Too many sign-in attempts. Wait a minute and try again."
        elif form.is_valid():
            user = authenticate(request, username=form.cleaned_data["email"], password=form.cleaned_data["password"])
            if user is not None:
                auth_login(request, user)  # also stores LastLoginAt
                target = request.POST.get("next") or request.GET.get("next")
                safe = target and url_has_allowed_host_and_scheme(target, {request.get_host()}, request.is_secure())
                return redirect(target if safe else "dashboard")
            error = "Invalid email or password."  # same message for "no such user" and "wrong password"
    return render(request, "sentinel/login.html", {"form": form, "error": error, "next": request.GET.get("next", "")},
                  status=429 if error and error.startswith("Too many") else 200)


@require_POST
def logout(request):
    auth_logout(request)
    return redirect("login")


# ---------------------------------------------------------------- pages
@login_required
def dashboard(request):
    return render(request, "sentinel/dashboard.html", {"page": "dashboard"})


@login_required
def section(request, page):
    """The pages that are views of the live state only (incidents, activity, building map, occupancy): the
    browser fills them from the event stream and the APIs, like the dashboard."""
    return render(request, f"sentinel/{page}.html", {"page": page})


@login_required
def floor_plans(request):
    return render(request, "sentinel/floor_plans.html", {"page": "floor_plans"})


@login_required
def ai(request):
    """AI service status and a test-image check. Results come from the real models; nothing is shown when they are missing."""
    context = {"page": "ai", "max_mb": settings.SENTINEL["AI_MAX_IMAGE_BYTES"] // (1024 * 1024)}
    if request.method == "POST":
        try:
            data = ai_client.read_upload(request, settings.SENTINEL["AI_MAX_IMAGE_BYTES"])
            if not AnalyzeThrottle().allow_request(request, None):
                raise ai_client.AiError(429, "Too many requests", "Too many test images. Wait a minute and try again.")
            result = ai_client.analyze(data)
            content_type = ai_client.image_type(data[:8])
            context.update(result=result, image=f"data:{content_type};base64,{base64.b64encode(data).decode()}")
        except ai_client.ImageRejected as e:
            context["error"] = str(e)
        except ai_client.AiError as e:
            context["error"] = f"{e.title}: {e.detail}"
    context["status"] = ai_client.status()
    return render(request, "sentinel/ai.html", context)


@login_required
def reports(request):
    """Incident analytics for a date range (GET form, so a report is a shareable link). Read-only."""
    today = timezone.now().date()
    form = ReportForm({"start": str(today - timedelta(days=6)), "end": str(today), **request.GET.dict()})
    report = services.incident_analytics(form.cleaned_data["start"], form.cleaned_data["end"]) if form.is_valid() else None
    if report:  # bar sizes: breakdowns relative to the total, days relative to the busiest day
        report.update(busiest=max(d["count"] for d in report["daily"]),
                      false_alarm_percent=None if report["falseAlarmRate"] is None else round(report["falseAlarmRate"] * 100, 1))
    breakdowns = report and [("By severity", "Severity", report["bySeverity"]), ("By source", "Source", report["bySource"])]
    periods = [(label, str(today - timedelta(days=days - 1)), str(today)) for label, days in (("Last 7 days", 7), ("Last 30 days", 30))]
    runs = services.evaluations()
    return render(request, "sentinel/reports.html", {"page": "reports", "form": form, "report": report, "breakdowns": breakdowns,
                                                     "periods": periods, "measured": [r for r in runs if not r.get("synthetic")],
                                                     "synthetic": [r for r in runs if r.get("synthetic")]},
                  status=200 if report else 400)


@login_required
def cameras(request):
    """Live Cameras; an Admin also adds (?add), edits (?edit=id) and deletes cameras here."""
    camera = CameraFeed.objects.filter(pk=request.GET["edit"]).first() if request.GET.get("edit") else None
    form = None
    if request.method == "POST":
        if not request.user.is_admin:
            return HttpResponseForbidden("Only an Admin can add, edit or delete cameras.")
        if "delete" in request.POST:
            target = CameraFeed.objects.filter(pk=request.POST["delete"]).first()
            if target:
                services.delete_camera(target)
                messages.success(request, f"Camera deleted: {target.name}")
            return redirect("cameras")
        form = CameraForm(request.POST, camera=camera)
        if form.is_valid():
            saved = services.save_camera(form, camera)
            messages.success(request, f"Camera saved: {saved.name} ({saved.location_zone})")
            return redirect("cameras")
    elif request.user.is_admin and ("add" in request.GET or camera):
        initial = {"feed_type": FeedType.CCTV, "stream_format": StreamFormat.SIMULATED, "maker": "imou", "camera_channel": 1}
        if camera:
            initial = {"id": camera.id, "name": camera.name, "feed_type": camera.feed_type, "location_zone": camera.location_zone,
                       "stream_url": mask_credentials(camera.stream_url), "stream_format": camera.stream_format, "maker": ""}
        form = CameraForm(initial=initial, camera=camera)
    context = {"page": "cameras", "form": form, "editing": camera}
    if request.user.is_admin:
        context.update(setup_cameras=[(c, mask_credentials(c.stream_url)) for c in services.cameras()], zones=existing_zones(),
                       feed_types=FeedType.choices, formats=StreamFormat.choices)
    return render(request, "sentinel/cameras.html", context)


def _device_page(request, kind, model, form_class, create, context):
    """Sensors and sprinklers: an Admin adds (?add) and deletes them on their own page; edited by deleting and adding."""
    form = None
    if request.method == "POST":
        if not request.user.is_admin:
            return HttpResponseForbidden(f"Only an Admin can add or delete {kind}s.")
        if "delete" in request.POST:
            target = model.objects.filter(pk=request.POST["delete"]).first()
            if target is not None and kind == "sprinkler" and target.is_active:
                messages.error(request, f"Sprinkler {target.id} is spraying: turn it off before deleting it.")
            elif target is not None:
                target.delete()  # the database removes a sensor's readings; its old incidents stay in the history
                messages.success(request, f"{kind.title()} deleted: {target.id}")
            return redirect(f"{kind}s")
        form = form_class(request.POST)
        if form.is_valid():
            create(form.cleaned_data)
            messages.success(request, f"{kind.title()} added: {form.cleaned_data['id']}")
            return redirect(f"{kind}s")
    show_form = request.user.is_admin and ("add" in request.GET or form is not None)
    if request.user.is_admin:
        context.update(zones=existing_zones(), show_form=show_form)
        context[f"{kind}_form"] = form
    return render(request, f"sentinel/{kind}s.html", {"page": f"{kind}s", **context}, status=400 if form is not None else 200)


@login_required
def sensors(request):
    return _device_page(request, "sensor", SensorNode, SensorForm, lambda d: SensorNode.objects.create(
        id=d["id"], type=d["type"], threshold=d["threshold"], location_zone=d["location_zone"], current_value=0),
        {"sensor_types": SensorType.choices})


@login_required
def sprinklers(request):
    return _device_page(request, "sprinkler", SmartSprinkler, SprinklerForm, lambda d: SmartSprinkler.objects.create(
        id=d["id"], zone=d["zone"], mode=d["mode"]),
        {"modes": SprinklerMode.choices})


@login_required
def notifications_page(request):
    """Alert channels, this browser's Firebase push, the latest deliveries and the system health: one page, read-only."""
    return render(request, "sentinel/notifications.html", {
        "page": "notifications", "channels": notifications.channel_status(),
        "deliveries": [{"at": d.timestamp, "incident": d.incident_id, "channel": d.details.split(":", 1)[0], "details": d.details}
                       for d in IncidentLog.objects.filter(type=IncidentLogType.NOTIFICATION).order_by("-id")[:20]]})


def service_worker(request):
    """Web Push service worker. Served from the site root so its scope covers every page."""
    path = finders.find("sentinel/sw.js")
    response = FileResponse(open(path, "rb"), content_type="text/javascript")
    response["Cache-Control"] = "no-cache"
    return response


# ---------------------------------------------------------------- live events (replaces the SignalR hub for dashboards)
async def event_stream(request):
    """Server-Sent Events: first the full snapshot, then every broadcast. The browser's EventSource reconnects by itself."""
    user = await request.auser()
    if not is_operator(user):
        return HttpResponse(status=401)
    queue = events.subscribe()  # before the snapshot, so nothing that happens meanwhile is missed

    async def stream():
        try:
            snapshot = await sync_to_async(services.snapshot)()
            yield f"event: snapshot\ndata: {json.dumps(snapshot, cls=JSONEncoder, separators=(',', ':'))}\n\n"
            events.delivered()  # resumed only after the server sent the previous chunk
            while events.is_subscribed(queue):
                try:
                    yield await asyncio.wait_for(queue.get(), events.KEEPALIVE_SECONDS)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                events.delivered()
        finally:
            events.unsubscribe(queue)

    response = StreamingHttpResponse(stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


# ---------------------------------------------------------------- MJPEG relay
async def _status_from_video(camera, status):
    """Without the AI service nothing else knows whether a camera works: the last time somebody opened its video decides."""
    if not settings.SENTINEL["AI_ENABLED"] and camera.status != status:
        await CameraFeed.objects.filter(pk=camera.id).aupdate(status=status)


async def camera_stream(request, camera_id):
    """Same-origin MJPEG relay for CCTV/drone feeds, shown in <img>. The session cookie authenticates it."""
    user = await request.auser()
    if not is_operator(user):
        return HttpResponse(status=401)
    camera = await CameraFeed.objects.filter(pk=camera_id).afirst()
    if camera is None:
        return HttpResponse(f"Camera '{camera_id}' not found.", status=404)
    source, scheme = camera.stream_url, urlsplit(camera.stream_url).scheme
    if camera.stream_format == StreamFormat.MJPEG and scheme in ("rtsp", "rtsps"):  # browsers cannot play RTSP: the relay converts it
        source = urllib.request.Request(f"{settings.SENTINEL['VIDEO_RELAY_URL']}/{camera.id}",
                                        headers={"X-Device-Key": settings.SENTINEL["DEVICE_API_KEY"] or ""})
    elif camera.stream_format != StreamFormat.MJPEG or scheme not in ("http", "https"):
        return HttpResponse("Proxy supports http(s) MJPEG feeds only; play HLS/MP4 directly.", status=400)
    try:
        upstream = await asyncio.to_thread(urllib.request.urlopen, source, timeout=30)
    except OSError as e:
        log.warning("MJPEG upstream for %s failed: %s", camera_id, e)
        await _status_from_video(camera, CameraStatus.OFFLINE)
        return HttpResponse(status=502)

    await _status_from_video(camera, CameraStatus.ONLINE)

    async def relay():
        try:
            while chunk := await asyncio.to_thread(upstream.read1, 65536):
                yield chunk
        finally:
            await asyncio.to_thread(upstream.close)

    response = StreamingHttpResponse(relay(), content_type=upstream.headers.get("Content-Type", "multipart/x-mixed-replace"))
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response
