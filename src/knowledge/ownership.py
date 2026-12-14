"""Stable owner identities. Library data outlives memory resets and owner deletion."""
import json
import uuid
from contextlib import closing
from pathlib import Path

from src.file_transaction import atomic_write_text, run_with_interprocess_lock
from src.node_identity import migrate_node_display_name
from .catalog import Catalog
from .contracts import LibraryConfig

FILENAME = 'knowledge_library.json'
LOCK_FILENAME = 'knowledge_library.lock'


def owned_id(directory: Path) -> str | None:
    path = Path(directory) / FILENAME
    if not path.exists():
        return None
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict) or set(value) != {'library_id'}:
        raise ValueError(f'Invalid knowledge ownership: {path}')
    identity = value['library_id']
    if not isinstance(identity, str) or uuid.UUID(identity).hex != identity:
        raise ValueError(f'Invalid knowledge library identity: {path}')
    return identity


def default_config(catalog: Catalog) -> dict:
    with closing(catalog.connect()) as db:
        db.execute('CREATE TABLE IF NOT EXISTS defaults(id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL)')
        row = db.execute('SELECT config FROM defaults WHERE id=1').fetchone()
    return json.loads(row[0]) if row else {}


def set_default(catalog: Catalog, key: str) -> dict:
    config = catalog.get(key)
    if not config.index_configured:
        raise ValueError('请先配置此知识库的向量模型')
    template = config.model_dump(exclude={'name', 'folder', 'source_mode', 'allow_mcp'})
    default_config(catalog)
    with closing(catalog.connect()) as db, db:
        db.execute('INSERT OR REPLACE INTO defaults VALUES(1,?)', (json.dumps(template),))
        # Existing configured libraries retain their independent index settings.
        for identity, raw in db.execute('SELECT id,config FROM libraries '
                                        'WHERE id NOT IN (SELECT id FROM deleted_libraries)').fetchall():
            previous = LibraryConfig.model_validate_json(raw)
            if not previous.index_configured:
                updated = LibraryConfig.model_validate({**previous.model_dump(), **template})
                # A configured generation must replay sources rather than reuse ready keyword-only chunks.
                catalog.write_config(db, identity, updated, index_changed=True)
    return {'embedding_model': config.embedding_model, 'embedding_url': config.embedding_url}


def ensure_owned(catalog: Catalog, directory: Path, name: str) -> str:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)

    def allocate():
        identity = owned_id(directory)
        if identity is None:
            identity = uuid.uuid4().hex
            # Write identity first; a retry repairs a crash before catalog commit.
            atomic_write_text(str(directory / FILENAME), json.dumps({'library_id': identity}))
        with closing(catalog.connect()) as db:
            if db.execute('SELECT 1 FROM libraries WHERE id=? UNION ALL '
                          'SELECT 1 FROM deleted_libraries WHERE id=? LIMIT 1', (identity, identity)).fetchone():
                return identity
        if catalog.index_root(identity).exists():
            raise ValueError('知识库索引存在但配置缺失，请恢复知识库配置后重试')
        config = LibraryConfig(name=name[:120], source_mode='application', allow_mcp=False,
                               **default_config(catalog))
        with closing(catalog.connect()) as db, db:
            db.execute('INSERT OR IGNORE INTO libraries(id,config) SELECT ?,? '
                       'WHERE NOT EXISTS (SELECT 1 FROM deleted_libraries WHERE id=?)',
                       (identity, config.model_dump_json(), identity))
        return identity

    return run_with_interprocess_lock(str(directory / LOCK_FILENAME), allocate)


def ensure_graph(workspace: Path, directory: Path):
    """Used at creation and startup, including existing graphs and nodes."""
    directory = Path(directory)
    catalog = Catalog(workspace)
    config_path = directory / 'config.json'
    config = json.loads(config_path.read_text(encoding='utf-8')) if config_path.is_file() else {}
    ensure_owned(catalog, directory, f"Graph · {config.get('name') or directory.name}")
    for path in directory.iterdir():
        if path.is_dir() and (path / 'config.json').is_file():
            node = json.loads((path / 'config.json').read_text(encoding='utf-8'))
            if node.get('type_id'):
                migrate_node_display_name(node)
                ensure_owned(catalog, path, f"{config.get('name') or directory.name} / {node.get('DisplayName') or path.name}")


def ensure_node(workspace: Path, directory: Path, name: str):
    directory = Path(directory)
    catalog = Catalog(workspace)
    graph = directory.parent
    config_path = graph / 'config.json'
    config = json.loads(config_path.read_text(encoding='utf-8')) if config_path.is_file() else {}
    graph_name = config.get('name') or graph.name
    ensure_owned(catalog, graph, f'Graph · {graph_name}')
    return ensure_owned(catalog, directory, f'{graph_name} / {name}')


def provision_existing(workspace: Path, graphs: Path):
    if not graphs.is_dir():
        return
    for graph in graphs.iterdir():
        if graph.is_dir() and ((graph / 'config.json').is_file() or graph.name in {'default', 'companion'}):
            ensure_graph(workspace, graph)
