"""Initialize newly committed accounts through each platform's account contract."""
import logging

from sqlalchemy import event, inspect, select

logger = logging.getLogger(__name__)


def enqueue(ids, platforms):
    from admin.db import SessionLocal
    from admin.models import Account
    from admin.accounts.post_login import enqueue_resources
    with SessionLocal() as db:
        account_platforms = dict(db.query(Account.id, Account.platform).filter(Account.id.in_(ids)).all())
    remaining = set(platforms)
    for account_id in ids:
        try:
            platform = account_platforms.get(account_id)
            enqueue_resources(account_id, sync_platforms=(platform,) if platform in remaining else ())
            remaining.discard(platform)
        except Exception:
            logger.exception("新账号 #%s 资源初始化入队失败", account_id)


def install(session_factory):
    if getattr(session_factory, '_account_onboarding_installed', False):
        return
    session_factory._account_onboarding_installed = True
    @event.listens_for(session_factory, "before_flush")
    def collect(db, _context, _instances):
        from admin.models import Account
        from admin.platform.registry import DEFAULT_PLATFORM
        accounts = [obj for obj in db.new if isinstance(obj, Account)]
        if not accounts:
            return
        state = db.info.setdefault("account_onboarding", {"accounts": [], "platforms": set()})
        state["accounts"].extend(accounts)
        for platform in {obj.platform or DEFAULT_PLATFORM for obj in accounts}:
            exists = db.execute(select(Account.id).where(Account.platform == platform).limit(1)).first()
            if exists is None:
                state["platforms"].add(platform)

    @event.listens_for(session_factory, "after_commit")
    def committed(db):
        if db.in_nested_transaction():
            return
        state = db.info.pop("account_onboarding", None)
        if state:
            ids = tuple(obj.id for obj in state["accounts"] if inspect(obj).persistent and obj.id)
            if ids:
                try:
                    enqueue(ids, tuple(state["platforms"]))
                except Exception:
                    logger.exception("新账号初始化入队失败，启动恢复任务将重试")

    @event.listens_for(session_factory, "after_rollback")
    def rollback(db):
        if not db.in_nested_transaction():
            db.info.pop("account_onboarding", None)
