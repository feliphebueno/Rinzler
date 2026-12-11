"""
Coverage for request-scoped authentication data.

`app.auth_data` used to be a plain attribute of the app, which is one object
per process. Under a threaded worker (gunicorn `gthread`), two requests
authenticated at the same time overwrote each other's data, and a handler
could act with another tenant's token. These tests pin the fix: inside a
request each instance sees only what that request set; outside a request the
attribute behaves as it always did.
"""

import threading

from django.test import RequestFactory

from rinzler import Rinzler
from rinzler.auth.base_auth_service import BaseAuthService
from rinzler.core.response import Response
from tests.helpers import CallbackSpy, make_app, make_router


class HeaderAuthService(BaseAuthService):
    """Authenticates from a header, the way onyxerp's JwtService does."""

    def __init__(self, open_routes=(), barrier=None):
        self.open_routes = set(open_routes)
        self.barrier = barrier
        self.calls = 0

    def authenticate(self, request, auth_route, actual_params) -> bool:
        self.calls += 1
        if auth_route in self.open_routes:
            return True
        self.auth_data = {"token": request.META["HTTP_X_TENANT"]}
        if self.barrier is not None:
            # Both requests have authenticated before either reads the data.
            self.barrier.wait(timeout=5)
        return True


def make_controller(seen, routes=("/whoami",)):
    def whoami(request, app, **params):
        seen[request.META.get("HTTP_X_TENANT", "anonymous")] = app.auth_data
        return Response({}, status=200)

    class Controller:
        def connect(self, app):
            register = app.get_end_point_register()
            for route in routes:
                register.get(route, whoami)
            return register

    return Controller


def get(router, path, tenant=None):
    headers = {"HTTP_X_TENANT": tenant} if tenant else {}
    return router.dispatch(RequestFactory().get(path, **headers))


def test_concurrent_requests_see_their_own_auth_data():
    app = make_app()
    app.set_auth_service(HeaderAuthService(barrier=threading.Barrier(2)))
    seen = {}

    def run(tenant):
        router = make_router(app, make_controller(seen))
        get(router, "/v1/whoami", tenant)

    threads = [threading.Thread(target=run, args=(t,)) for t in ("tenant-a", "tenant-b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert seen == {"tenant-a": {"token": "tenant-a"}, "tenant-b": {"token": "tenant-b"}}


def test_open_route_does_not_inherit_the_previous_request_auth_data():
    app = make_app()
    app.set_auth_service(HeaderAuthService(open_routes={"GET_v1/open"}))
    seen = {}
    controller = make_controller(seen, routes=("/whoami", "/open"))

    get(make_router(app, controller), "/v1/whoami", "tenant-a")
    get(make_router(app, controller), "/v1/open")

    assert seen["anonymous"] == {}


def test_auth_data_read_before_authentication_is_empty():
    """Controllers build their services in connect(), before authentication."""
    app = make_app()
    app.set_auth_service(HeaderAuthService())
    read_in_connect = []
    seen = {}
    inner = make_controller(seen)

    class Controller:
        def connect(self, app):
            read_in_connect.append(app.auth_data)
            return inner().connect(app)

    get(make_router(app, Controller), "/v1/whoami", "tenant-a")
    get(make_router(app, Controller), "/v1/whoami", "tenant-b")

    assert read_in_connect == [{}, {}]


def test_callback_receives_the_request_auth_data_without_authenticating_again():
    app = make_app()
    service = HeaderAuthService()
    app.set_auth_service(service)
    spy = CallbackSpy()
    app.set_response_callback(spy)

    get(make_router(app, make_controller({})), "/v1/whoami", "tenant-a")

    assert service.calls == 1
    assert spy.calls[0]["auth_data"] == {"token": "tenant-a"}


def test_callback_auth_data_is_none_when_no_route_matched():
    app = make_app()
    app.set_auth_service(HeaderAuthService())
    spy = CallbackSpy()
    app.set_response_callback(spy)

    get(make_router(app, make_controller({})), "/v1/missing", "tenant-a")

    assert spy.calls[0]["auth_data"] is None


def test_instances_keep_separate_auth_data_inside_a_request():
    """SocialAPI's _AppProxy subclasses Rinzler without calling its __init__."""

    class Proxy(Rinzler):
        def __init__(self, auth_data=None):
            self.app_name = "proxy"
            self.auth_data = auth_data or {}

    app = make_app()
    app.set_auth_service(HeaderAuthService())
    proxies = {}

    def whoami(request, app, **params):
        proxies["with_data"] = Proxy(auth_data={"token": "proxy"})
        proxies["empty"] = Proxy()
        return Response({}, status=200)

    class Controller:
        def connect(self, app):
            register = app.get_end_point_register()
            register.get("/whoami", whoami)
            return register

    get(make_router(app, Controller), "/v1/whoami", "tenant-a")

    assert proxies["with_data"].auth_data == {"token": "proxy"}
    assert proxies["empty"].auth_data == {}


def test_outside_a_request_the_attribute_behaves_as_before():
    """Background threads, workers and tests read and write it directly."""
    app = make_app()
    app.auth_data = {"token": "set-by-hand"}
    read_from_thread = []

    thread = threading.Thread(target=lambda: read_from_thread.append(app.auth_data))
    thread.start()
    thread.join(timeout=5)

    assert app.auth_data == {"token": "set-by-hand"}
    assert read_from_thread == [{"token": "set-by-hand"}]


def test_outside_a_request_a_fresh_instance_starts_empty():
    assert make_app().auth_data == {}
    assert BaseAuthService().auth_data == {}


def test_mutating_auth_data_inside_a_request_persists_for_that_request():
    app = make_app()
    app.set_auth_service(HeaderAuthService())
    seen = {}

    def whoami(request, app, **params):
        app.auth_data["extra"] = 1
        seen["after"] = app.auth_data
        return Response({}, status=200)

    class Controller:
        def connect(self, app):
            register = app.get_end_point_register()
            register.get("/whoami", whoami)
            return register

    get(make_router(app, Controller), "/v1/whoami", "tenant-a")

    assert seen["after"] == {"token": "tenant-a", "extra": 1}
