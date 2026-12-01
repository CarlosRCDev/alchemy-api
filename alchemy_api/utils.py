from collections import namedtuple
import logging
from os import getenv
from sqlalchemy.engine import URL, make_url
from sqlalchemy.engine.row import Row
from sqlalchemy.exc import ArgumentError
from sqlalchemy.engine.cursor import CursorResult

_logger = logging.getLogger(__name__)


class DbException(Exception):
    def __init__(self, rsp):
        super().__init__(rsp.text)
        self.status_code = rsp.status_code
        self.trace = None if rsp.trace is False else rsp.trace
    
    def __str__(self) -> str:
        return ", ".join(self.args)

error = namedtuple(
    "error",
    "text status_code trace",
    defaults=[400, None]
    )

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


def env_bool(name:str, default:bool=False) -> bool:
    """Boolean environment variable: 1/true/yes/on or 0/false/no/off (any case)"""
    value = getenv(name)
    if value is None:
        return default
    value = value.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ValueError(f"Not valid boolean in env var {name}: {value!r}")


# MariaDB/MySQL types: (SQLAlchemy dialect+driver, charset). Same drivers, different dialect
_MYSQL_TYPES = {
    "mariadb": ("mariadb+pymysql", "utf8"),
    "async_mariadb": ("mariadb+aiomysql", "utf8"),
    "mysql": ("mysql+pymysql", "utf8mb4"),
    "async_mysql": ("mysql+aiomysql", "utf8mb4"),
}


def _read_uri(cfg_data) -> str | None:
    """SQLAlchemy url given directly: "uri" in the config, else DB_URI when the config has no type"""
    uri = cfg_data.get("uri")
    if uri is None and "type" not in cfg_data:
        uri = getenv("DB_URI")
    if uri is None:
        return None
    if not isinstance(uri, str) or not uri.strip():
        raise DbException(error("Not valid uri: it must be a non empty string", 400)) from None
    try:
        make_url(uri.strip())
    except ArgumentError:
        # The uri may hold a password, so it is not included in the message
        raise DbException(error("Not valid uri: it is not a SQLAlchemy url", 400)) from None
    return uri.strip()


def _build_url(drivername:str, user, password, server=None, port=None, db=None, query:dict=None) -> str:
    """SQLAlchemy url as text, with user and password escaped (a password may hold # @ : / % ?)"""
    if port is not None and port != "":
        try:
            port = int(port)
        except (TypeError, ValueError):
            raise DbException(error(f"Not valid port: {port}", 400)) from None
    else:
        port = None
    url = URL.create(
        drivername,
        username=user,
        password=password,
        host=server,
        port=port,
        database=db,
        query=query or {},
    )
    return url.render_as_string(hide_password=False)


def read_cnx_data(cfg_data):
    uri = _read_uri(cfg_data)
    type_ = cfg_data.get("type", getenv("DB_TYPE"))
    # The env var is only read (and validated) when the config has no show_query
    show_query = cfg_data["show_query"] if "show_query" in cfg_data else env_bool("DB_SHOW_QUERY")
    modifiers = cfg_data.get("modifiers", {})
    cnx_data_extra = cfg_data.get("cnx_data_extra", {})
    if uri:
        cnx_data = uri
    elif type_ == "oracle":
        server = cfg_data.get("server", getenv("DB_SERVER"))
        port = cfg_data.get("port", getenv("DB_PORT"))
        sid = cfg_data.get("sid", getenv("DB_SID"))
        user = cfg_data.get("user", getenv("DB_USER"))
        password = cfg_data.get("password", getenv("DB_PASSWORD"))
        dsn = cfg_data.get("dsn", getenv("DB_DSN"))
        thick_mode = cfg_data.pop("thick_mode", False)
        service_name = cfg_data.pop("service_name", getenv("DB_SERVICE_NAME"))
        if not dsn:
            from oracledb import makedsn
            dsn = makedsn(server, port, sid=sid, service_name=service_name)
        else:
            from oracledb import is_thin_mode
            if thick_mode:
                from oracledb import init_oracle_client
                init_oracle_client()
            _logger.info("Oracle thick mode: %s", not is_thin_mode())
        cnx_data = _build_url("oracle+oracledb", user, password, server=dsn)
    elif type_ in _MYSQL_TYPES:
        server = cfg_data.get("server", getenv("DB_SERVER"))
        port = cfg_data.get("port", getenv("DB_PORT"))
        user = cfg_data.get("user", getenv("DB_USER"))
        password = cfg_data.get("password", getenv("DB_PASSWORD"))
        db = cfg_data.get("db", getenv("DB_DB"))
        driver, charset = _MYSQL_TYPES[type_]
        cnx_data = _build_url(driver, user, password, server, port, db, {"charset": charset})
    elif type_ == "mssql":
        server = cfg_data.get("server", getenv("DB_SERVER"))
        port = cfg_data.get("port", getenv("DB_PORT"))
        user = cfg_data.get("user", getenv("DB_USER"))
        password = cfg_data.get("password", getenv("DB_PASSWORD"))
        db = cfg_data.get("db", getenv("DB_DB"))
        cnx_data = _build_url("mssql+pymssql", user, password, server, port, db, {"charset": "utf8"})
    elif type_ == "sqlite":
        path = cfg_data.get("path", getenv("DB_PATH"))
        cnx_data = f"sqlite:///{path}"
    elif type_ == "psycopg":
        server = cfg_data.get("server", getenv("DB_SERVER"))
        port = cfg_data.get("port", getenv("DB_PORT"))
        user = cfg_data.get("user", getenv("DB_USER"))
        password = cfg_data.get("password", getenv("DB_PASSWORD"))
        db = cfg_data.get("db", getenv("DB_DB"))
        cnx_data = _build_url("postgresql+psycopg", user, password, server, port, db)
    else:
        raise DbException(error(f"Not valid type: {type_}", 400)) from None
    _config_log = cfg_data.get("log", {})
    config_log = {}
    if _config_log:
        config_log.setdefault("level_log", _config_log.get("level_log", "INFO"))
        config_log.setdefault("log_path", _config_log.get("path", None))
        try:
            backup_count = int(_config_log.get("backup_count", 10))
        except (TypeError, ValueError):
            _logger.warning(
                "Invalid backup_count %r; using default value 10",
                _config_log.get("backup_count"),
                exc_info=True,
            )
            backup_count = 10
        config_log.setdefault("backup_count", backup_count)
    
    if not config_log.get("log_path"):
        config_log = {}    
    
    return cnx_data, cnx_data_extra, show_query, modifiers, config_log

def to_dict(obj):
    """
    Transform SQLAlhemy return to list of dict

    Parameters
    -----------
    obj:
        list of LegacyRow or LegacyRow
    
    Returns
    ---------
    list(dict):
        SQL columns and data
    """
    if obj is None: return []
    elif isinstance(obj, list): return [to_dict(i)[0] for i in obj]
    elif isinstance(obj, Row): return [obj._asdict()]
    else: raise TypeError("Not Row, type:" + str(type(obj)))
    
def _read_file_reverse(file_path):
    with open(file_path, 'rb') as f:
        buffer_size = 8192  # Size of chunks to read
        f.seek(0, 2)  # Go to the end of the file
        pointer_location = f.tell()
        buffer = b''

        while pointer_location > 0:
            read_size = min(buffer_size, pointer_location)
            pointer_location -= read_size
            f.seek(pointer_location)
            # The new chunk goes before what is left from the previous one
            buffer = f.read(read_size) + buffer
            lines = buffer.split(b'\n')

            if pointer_location > 0:
                # The first line in the buffer might be incomplete, keep it for the next chunk
                buffer = lines[0]
                lines = lines[1:]
            else:
                buffer = b''

            for line in reversed(lines):
                yield line.decode('utf-8')

def read_file_reverse(file_path:str, n_line:int=None):
    lines = []
    for line in _read_file_reverse(file_path):
        if line:
            lines.append(line)
        if n_line and len(lines) >= n_line:
            break
    return lines

def return_inserted(result_db):
    if isinstance(result_db, list):
        _result_db = []
        for result in result_db:
            _result_db.append(return_inserted(result))
        return _result_db
    elif isinstance(result_db, CursorResult):
        return result_db.returned_defaults._asdict() if result_db.returned_defaults else result_db.inserted_primary_key._asdict() if result_db.inserted_primary_key else {}
    else:
        return {}
