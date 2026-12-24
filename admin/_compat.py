"""Legacy Python paths. Only redirected imports reach the loader, never eager-import services."""
from importlib import import_module
from importlib.util import spec_from_file_location
import os
import sys

_ALIASES = {
    'admin.abuse_guard': 'admin.access.abuse_guard',
    'admin.account_binding': 'admin.routing.account_binding',
    'admin.account_health': 'admin.accounts.account_health',
    'admin.account_onboarding': 'admin.accounts.account_onboarding',
    'admin.account_tags': 'admin.accounts.account_tags',
    'admin.agent': 'admin.media.agent',
    'admin.alerting': 'admin.observability.alerting',
    'admin.auth_locks': 'admin.accounts.auth_locks',
    'admin.ban_recheck': 'admin.accounts.ban_recheck',
    'admin.billing': 'admin.billing_services.billing',
    'admin.capacity_queue': 'admin.routing.capacity_queue',
    'admin.client_identity': 'admin.clients.client_identity',
    'admin.client_ip': 'admin.access.client_ip',
    'admin.client_paths': 'admin.clients.client_paths',
    'admin.client_profile': 'admin.clients.client_profile',
    'admin.credential_expiry': 'admin.accounts.credential_expiry',
    'admin.credit_journal': 'admin.observability.credit_journal',
    'admin.credits': 'admin.billing_services.credits',
    'admin.daily_activity': 'admin.platform.workbuddy.services.daily_activity',
    'admin.device_identity': 'admin.clients.device_identity',
    'admin.dynamic_text': 'admin.platform.qoder.core.dynamic_text',
    'admin.env_guard': 'admin.runtime.env_guard',
    'admin.env_sync': 'admin.runtime.env_sync',
    'admin.export_files': 'admin.runtime.export_files',
    'admin.export_guard': 'admin.runtime.export_guard',
    'admin.gateway_limits': 'admin.routing.gateway_limits',
    'admin.growth_center': 'admin.platform.workbuddy.services.growth_center',
    'admin.growth_plan': 'admin.platform.workbuddy.services.growth_plan',
    'admin.growth_plans': 'admin.platform.workbuddy.services.growth_plans',
    'admin.health': 'admin.observability.health',
    'admin.http_keepalive': 'admin.networking.http_keepalive',
    'admin.http_shared': 'admin.networking.http_shared',
    'admin.invitation': 'admin.access.invitation',
    'admin.ip_access': 'admin.access.ip_access',
    'admin.ip_activity': 'admin.access.ip_activity',
    'admin.jobrunner': 'admin.jobs.jobrunner',
    'admin.join_gate': 'admin.access.join_gate',
    'admin.join_invite': 'admin.access.join_invite',
    'admin.join_limits': 'admin.access.join_limits',
    'admin.keepalive_spread': 'admin.jobs.keepalive_spread',
    'admin.lifecycle': 'admin.runtime.lifecycle',
    'admin.lifecycle_control': 'admin.runtime.lifecycle_control',
    'admin.loop_watch': 'admin.observability.loop_watch',
    'admin.maintenance': 'admin.runtime.maintenance',
    'admin.managed_worker': 'admin.jobs.managed_worker',
    'admin.media_service': 'admin.media.media_service',
    'admin.mobile_stream': 'admin.media.mobile_stream',
    'admin.model_alias': 'admin.routing.model_alias',
    'admin.model_busy': 'admin.routing.model_busy',
    'admin.model_catalog': 'admin.routing.model_catalog',
    'admin.model_desc': 'admin.routing.model_desc',
    'admin.model_limits': 'admin.routing.model_limits',
    'admin.model_listing': 'admin.routing.model_listing',
    'admin.money': 'admin.billing_services.money',
    'admin.network': 'admin.networking.network',
    'admin.observation': 'admin.observability.observation',
    'admin.pool': 'admin.routing.pool',
    'admin.post_login': 'admin.accounts.post_login',
    'admin.process_memory': 'admin.observability.process_memory',
    'admin.proxy_egress': 'admin.networking.proxy_egress',
    'admin.proxy_pool': 'admin.networking.proxy_pool',
    'admin.public_auth': 'admin.access.public_auth',
    'admin.ratelimit': 'admin.access.ratelimit',
    'admin.real_credits': 'admin.platform.workbuddy.services.real_credits',
    'admin.request_audit': 'admin.observability.request_audit',
    'admin.request_metrics': 'admin.observability.request_metrics',
    'admin.request_payload': 'admin.observability.request_payload',
    'admin.request_scheduling': 'admin.routing.request_scheduling',
    'admin.resource_guard': 'admin.runtime.resource_guard',
    'admin.retention': 'admin.observability.retention',
    'admin.rollup': 'admin.observability.rollup',
    'admin.routing_policy': 'admin.routing.routing_policy',
    'admin.runtime_settings': 'admin.runtime.runtime_settings',
    'admin.schedule_claim': 'admin.jobs.schedule_claim',
    'admin.schedule_timing': 'admin.jobs.schedule_timing',
    'admin.scheduler': 'admin.jobs.scheduler',
    'admin.scheduler_service': 'admin.jobs.scheduler_service',
    'admin.secret_box': 'admin.access.secret_box',
    'admin.security': 'admin.access.security',
    'admin.selection_order': 'admin.routing.selection_order',
    'admin.sentinel': 'admin.observability.sentinel',
    'admin.session_store': 'admin.access.session_store',
    'admin.sms_budget': 'admin.access.sms_budget',
    'admin.sse_frames': 'admin.media.sse_frames',
    'admin.stats_cache': 'admin.observability.stats_cache',
    'admin.subprocess_quiet': 'admin.runtime.subprocess_quiet',
    'admin.traffic_stats': 'admin.observability.traffic_stats',
    'admin.ui_updates': 'admin.runtime.ui_updates',
    'admin.upstream_auth_guard': 'admin.networking.upstream_auth_guard',
    'admin.upstream_dispatch': 'admin.networking.upstream_dispatch',
    'admin.upstream_errors': 'admin.networking.upstream_errors',
    'admin.upstream_http': 'admin.networking.upstream_http',
    'admin.video_merge': 'admin.media.video_merge',
}


class _Redirect:
    @classmethod
    def find_spec(cls, fullname, path=None, target=None):
        if fullname in _ALIASES and sys.modules.get(__package__) is _package:
            return spec_from_file_location(fullname, _origin(fullname), loader=cls)

    @staticmethod
    def _target_loader(fullname):
        module = import_module(fullname)
        spec = getattr(module, "__spec__", None)
        return getattr(module, "__name__", fullname), getattr(spec, "loader", None)

    @classmethod
    def get_code(cls, fullname):
        """Support ``python -m admin.<legacy>`` (runpy asks the loader for code)."""
        target_name, loader = cls._target_loader(fullname)
        get_code = getattr(loader, "get_code", None)
        if get_code is None:
            raise ImportError(f"{fullname} redirects to {target_name} without a code loader")
        code = get_code(target_name)
        if code is None:
            raise ImportError(f"no code object available for {target_name}")
        return code

    @classmethod
    def get_source(cls, fullname):
        target_name, loader = cls._target_loader(fullname)
        get_source = getattr(loader, "get_source", None)
        return get_source(target_name) if get_source is not None else None

    @staticmethod
    def create_module(spec):
        return None

    @staticmethod
    def exec_module(module):
        name = module.__name__
        sys.modules[name] = import_module(_ALIASES[name])


# Keep the finder scoped to this instance of admin (test harnesses may isolate imports).
_package = sys.modules[__package__]
sys.meta_path.append(_Redirect)


def _origin(fullname):
    """Real file behind a legacy alias; used as spec.origin so runpy's sys.argv[0] is set."""
    parts = _ALIASES[fullname].split(".")[1:]
    base = os.path.dirname(os.path.abspath(_package.__file__))
    path = os.path.join(base, *parts)
    return path + ".py"


def _legacy_platform():
    from .platform.registry import DEFAULT_PLATFORM
    package = f"{__package__}.platform.{DEFAULT_PLATFORM}"
    try:
        module = import_module(package)
    except ModuleNotFoundError as exc:
        if exc.name != package:
            raise
    else:
        _ALIASES.update(getattr(module, "LEGACY_MODULES", {}))


#: 平台旧别名是**可选**的：默认平台的包没装/装不上时，82+ 条核心别名（上面那张表）
#: 已经随 `sys.meta_path.append(_Redirect)` 生效了，不能因为它再把整个 admin 装崩。
try:
    _legacy_platform()
except Exception:  # noqa: BLE001 - 只影响平台旧路径，不影响核心别名
    pass
