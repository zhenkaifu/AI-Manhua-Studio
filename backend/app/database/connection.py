from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, DeclarativeBase

from app.core.paths import DATABASE_DIR

DATABASE_URL = f"sqlite:///{DATABASE_DIR / 'manhua.db'}"

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False},
)


def apply_sqlite_pragmas(dbapi_connection, connection_record=None) -> None:
    """统一 SQLite 连接初始化：开启外键约束 + 写锁等待。

    抽成独立函数，便于测试用临时库注册完全一致的行为（否则测试无法
    真实覆盖外键约束），生产路径不变。
    """
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=5000")  # 写锁竞争时等待而非立即报错
    cursor.close()


event.listen(engine, "connect", apply_sqlite_pragmas)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    """FastAPI 依赖：每次请求一个会话。

    注意：调用时才解析模块级 ``SessionLocal``，因此测试替换模块属性后
    该依赖（以及所有延迟导入 SessionLocal 的 worker/service）自动指向隔离库。
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
