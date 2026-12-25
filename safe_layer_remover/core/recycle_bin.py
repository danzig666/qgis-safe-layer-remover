"""Session recycle bin.

Every entry keeps what QGIS throws away when a layer is removed, so that undo brings back the same
layer (same id) into the same place:

* the layer's own XML (restored with ``QgsProject.readLayer``, which keeps the layer id),
  plus a QLR file as a fallback,
* its position and settings in the layer tree,
* the data of memory layers (written to a temporary GeoPackage, not kept in RAM),
* the project state QGIS drops together with the layer: relations, joins of other layers pointing to
  it, map theme records, locked layer sets of layout maps, atlas coverage, layout attribute tables,
  group layer membership, snapping, avoid overlap and terrain settings.

Everything lives in a temporary folder that is deleted at the end of the session, when another
project is opened, when the bin is emptied or when the plugin is unloaded.
"""

from __future__ import annotations

import os
import re
import shutil
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional
from urllib.parse import unquote

from qgis.core import (
    QgsFeature,
    QgsFeatureRequest,
    QgsLayerDefinition,
    QgsLayerTreeGroup,
    QgsLayerTreeLayer,
    QgsMapThemeCollection,
    QgsPolymorphicRelation,
    QgsProject,
    QgsReadWriteContext,
    QgsRelation,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsVectorLayerJoinInfo,
)
from qgis.PyQt.QtCore import QObject, QTemporaryDir, QTimer, pyqtSignal
from qgis.PyQt.QtXml import QDomDocument

import qgis.core as qcore

from .classifier import classify
from .log import log_warning
from .model import Badge
from .texts import tr

DEFAULT_MAX_ENTRIES = 50

# fields of QgsMapThemeCollection.MapThemeLayerRecord that are copied by value
_THEME_RECORD_FIELDS = ("usingCurrentStyle", "currentStyle", "usingLegendItems", "checkedLegendItems",
                        "expandedLegendItems", "expandedLayerNode", "isVisible")


@dataclass
class BinEntry:
    entry_id: str
    batch_id: str
    layer_id: str
    name: str
    badges: list[Badge]
    deleted_at: datetime
    qlr_path: str
    group_path: list[str]
    index: int
    group_indices: list[int] = field(default_factory=list)  # position of each group of group_path
    group_states: list[tuple] = field(default_factory=list)  # (checked, expanded, exclusive) of those groups
    removal_no: int = 0                              # positions of a later removal were read later
    in_tree: bool = True                             # False: the layer is not shown in the Layers panel
    visible: bool = True
    expanded: bool = True
    node_properties: dict = field(default_factory=dict)  # custom properties of the layer tree node
    order_index: int = -1                            # place in the custom layer order, -1 = none
    layer_xml: str = ""
    data_path: Optional[str] = None                  # GeoPackage with the memory layer features
    data_layer: Optional[QgsVectorLayer] = field(default=None, repr=False)  # in-memory fallback copy
    data_skipped: bool = False                       # memory layer too large, data not kept
    is_memory: bool = False
    feature_count: int = 0
    subset: str = ""                                 # filter of a memory layer (not part of its XML)
    automatic: bool = False                          # snapshot of a removal outside the plugin
    relations: list[QgsRelation] = field(default_factory=list, repr=False)
    joins: list[tuple[str, QgsVectorLayerJoinInfo]] = field(default_factory=list, repr=False)
    themes: list[tuple[str, dict]] = field(default_factory=list, repr=False)
    layout_maps: list[tuple[str, str, int]] = field(default_factory=list)   # (layout, item uuid, index)
    group_layers: list[tuple[str, int]] = field(default_factory=list)       # (group layer id, index)
    virtual_dependents: list[str] = field(default_factory=list)
    tree_group: Optional[tuple[list[str], list[int]]] = None   # group layer: the tree group it renders
    atlases: list[tuple[str, bool]] = field(default_factory=list)           # (layout, atlas enabled)
    tables: list[tuple[str, str, list, list]] = field(default_factory=list, repr=False)  # layout tables
    snapping: Any = field(default=None, repr=False)
    avoid_intersections: bool = False
    terrain: bool = False


@dataclass
class RestoreResult:
    restored: list[str] = field(default_factory=list)          # layer ids after restore
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    new_ids: dict[str, str] = field(default_factory=dict)      # original id -> new id, when it changed


def group_path_of(node) -> list[str]:
    path: list[str] = []
    parent = node.parent() if node is not None else None
    while parent is not None and parent.parent() is not None:
        path.append(parent.name())
        parent = parent.parent()
    path.reverse()
    return path


def group_indices_of(node) -> list[int]:
    """Index of every group of group_path_of(node) inside its own parent (root first)."""
    out: list[int] = []
    group = node.parent() if node is not None else None
    while group is not None and group.parent() is not None:
        out.append(group.parent().children().index(group))
        group = group.parent()
    out.reverse()
    return out


def group_states_of(node) -> list[tuple]:
    """(checked, expanded, mutually exclusive) of every group of group_path_of(node)."""
    out: list[tuple] = []
    group = node.parent() if node is not None else None
    while group is not None and group.parent() is not None:
        out.append((group.itemVisibilityChecked(), group.isExpanded(), group.isMutuallyExclusive()))
        group = group.parent()
    out.reverse()
    return out


def mentions(layer: QgsVectorLayer, layer_id: str, name: str) -> bool:
    """Whether the definition of a virtual layer contains the id or the name of another layer."""
    text = unquote(layer.source()).lower()
    return layer_id.lower() in text or (
        bool(name) and re.search(r"(?<!\w)" + re.escape(name.lower()) + r"(?!\w)", text) is not None)


def all_features(layer: QgsVectorLayer) -> QgsVectorLayer:
    """The layer itself, or an unfiltered copy: a filter must not hide data that is about to be lost."""
    if layer.providerType() != "memory" or not layer.subsetString():
        return layer
    if layer.isEditable():
        # a clone has no unsaved edits, and the filter of a layer can't be changed while it is edited
        provider, subset = layer.dataProvider(), layer.subsetString()
        provider.setSubsetString("")
        try:
            return layer.materialize(QgsFeatureRequest())
        finally:
            provider.setSubsetString(subset)
    copy = layer.clone()
    copy.setSubsetString("")
    return copy


def write_vector_copy(layer: QgsVectorLayer, path: str, layer_name: str = "data") -> tuple[bool, str]:
    """Write `layer` into a GeoPackage. Returns (ok, error message)."""
    layer = all_features(layer)
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    options.layerName = layer_name
    options.fileEncoding = "UTF-8"
    # GeoPackage uses a column called "fid" as its unique feature id. Layers copied from a GeoPackage
    # often carry a plain "fid" attribute (with repeated values after copy / paste): give the
    # GeoPackage id column another name so "fid" is written as an ordinary field.
    field_names = {f.name().lower() for f in layer.fields()}
    if "fid" in field_names:
        fid_column, i = "fid_gpkg", 2
        while fid_column in field_names:
            fid_column, i = f"fid_gpkg{i}", i + 1
        options.layerOptions = [f"FID={fid_column}"]
    ctx = QgsProject.instance().transformContext()
    # VERIFY: writeAsVectorFormatV3 (QGIS >= 3.20) returns (error, message, new_filename, new_layer)
    if hasattr(QgsVectorFileWriter, "writeAsVectorFormatV3"):
        res = QgsVectorFileWriter.writeAsVectorFormatV3(layer, path, ctx, options)
    else:  # pragma: no cover
        res = QgsVectorFileWriter.writeAsVectorFormatV2(layer, path, ctx, options)
    error = res[0] if isinstance(res, tuple) else res
    message = res[1] if isinstance(res, tuple) and len(res) > 1 else ""
    return error == QgsVectorFileWriter.WriterError.NoError, short_error(message)


def short_error(message: str, limit: int = 300) -> str:
    """Collapse the per-feature error list of QgsVectorFileWriter into one readable line."""
    text = " ".join((message or "").split())
    parts = [p.strip() for p in re.split(r"(?=Feature creation error)", text) if p.strip()]
    errors = [p for p in parts if p.startswith("Feature creation error")]
    others = [p for p in parts if not p.startswith("Feature creation error")]
    if len(errors) > 1:
        tail = errors[-1]
        # the writer appends its summary ("Only N of M features written.") to the last error
        summary = ""
        m = re.search(r"\)\s*(Only .*)$", tail)
        if m:
            summary = m.group(1)
        first = re.sub(r"\s*Only \d+ of \d+ features written\.*$", "", errors[0])
        text = " ".join(others + [first, tr("(+{n} hasonló hiba)").format(n=len(errors) - 1), summary]).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _layer_xml(layer) -> str:
    doc = QDomDocument("qgis")
    el = doc.createElement("maplayer")
    doc.appendChild(el)
    if not layer.writeLayerXml(el, doc, QgsReadWriteContext()):
        return ""
    return doc.toString()


class RecycleBin(QObject):
    changed = pyqtSignal()

    def __init__(self, project: Optional[QgsProject] = None, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._project = project
        self._tmp: Optional[QTemporaryDir] = None
        self.entries: list[BinEntry] = []
        self.max_entries = DEFAULT_MAX_ENTRIES
        # tracking (filled while QGIS is about to remove things)
        self._pending_positions: dict[str, dict] = {}
        self._removal_no = 0
        self._theme_cache: dict[str, list[tuple[str, dict]]] = {}
        self._theme_cache_dirty = False
        self.theme_cache_delay_ms = 1500
        # whether automatic snapshots are expected (only then is an up to date theme cache worth it)
        self.eager_theme_cache = lambda: False
        self._theme_timer = QTimer(self)
        self._theme_timer.setSingleShot(True)
        self._theme_timer.timeout.connect(self._rebuild_theme_cache)
        self._conns: list = []

    @property
    def project(self) -> QgsProject:
        return self._project or QgsProject.instance()

    def _dir(self) -> str:
        if self._tmp is None or not self._tmp.isValid():
            self._tmp = QTemporaryDir()
            self._tmp.setAutoRemove(True)
        return self._tmp.path()

    def __len__(self) -> int:
        return len(self.entries)

    # ------------------------------------------------------------------ tracking
    def start_tracking(self) -> None:
        """Watch the layer tree (positions) and map themes (cache) so removals can be undone exactly."""
        self.stop_tracking()
        root = self.project.layerTreeRoot()
        self._conns.append(root.willRemoveChildren.connect(self._on_will_remove_children))
        themes = self.project.mapThemeCollection()
        for sig in ("mapThemesChanged", "mapThemeChanged"):
            if hasattr(themes, sig):
                self._conns.append(getattr(themes, sig).connect(self._invalidate_theme_cache))
        self._invalidate_theme_cache()

    def stop_tracking(self) -> None:
        for conn in self._conns:
            try:
                QObject.disconnect(conn)
            except (TypeError, RuntimeError):
                pass
        self._conns = []

    def _on_will_remove_children(self, node, index_from: int, index_to: int) -> None:
        """Remember tree positions: the Layers panel removes the node before the layer is removed."""
        try:
            if self._theme_cache_dirty and self.eager_theme_cache():
                # the layers are still in the project here: safe moment to refresh the theme cache
                self._rebuild_theme_cache()
            children = node.children()
            self._removal_no += 1
            for i in range(index_from, index_to + 1):
                child = children[i]
                layers = [child] if isinstance(child, QgsLayerTreeLayer) else child.findLayers()
                for lnode in layers:
                    self._pending_positions[lnode.layerId()] = self._position(lnode)
        except Exception as exc:  # noqa: BLE001 - tracking must never break QGIS
            log_warning(f"Layer tree position tracking failed: {exc}")

    def _position(self, node) -> dict:
        """BinEntry fields that describe a layer tree node."""
        parent = node.parent()
        root = self.project.layerTreeRoot()
        order = [lyr.id() for lyr in root.customLayerOrder()] if root.hasCustomLayerOrder() else []
        return {
            "group_path": group_path_of(node),
            "index": parent.children().index(node) if parent is not None else 0,
            "group_indices": group_indices_of(node),
            "group_states": group_states_of(node),
            "removal_no": self._removal_no,
            "visible": node.itemVisibilityChecked(),
            "expanded": node.isExpanded(),
            "node_properties": {k: node.customProperty(k) for k in node.customProperties()
                                if not k.startswith("embedded")},
            "order_index": order.index(node.layerId()) if node.layerId() in order else -1,
        }

    def was_in_layer_tree(self, layer_id: str) -> bool:
        """True if the layer is (or was, just before this removal) shown in the Layers panel."""
        if layer_id in self._pending_positions:
            return True
        return self.project.layerTreeRoot().findLayer(layer_id) is not None

    def _invalidate_theme_cache(self, *args) -> None:
        # rebuilt lazily outside the removal: reading theme records while QGIS removes a layer is unsafe
        self._theme_cache_dirty = True
        # rebuilt when the project has been quiet for a moment (several changes, one rebuild)
        self._theme_timer.start(self.theme_cache_delay_ms)

    def _rebuild_theme_cache(self) -> None:
        if not self._theme_cache_dirty:
            return
        cache: dict[str, list[tuple[str, dict]]] = defaultdict(list)
        try:
            coll = self.project.mapThemeCollection()
            for theme in coll.mapThemes():
                for rec in coll.mapThemeState(theme).layerRecords():
                    layer = rec.layer()
                    if layer is None:
                        continue
                    cache[layer.id()].append((theme, {f: getattr(rec, f) for f in _THEME_RECORD_FIELDS
                                                      if hasattr(rec, f)}))
        except Exception as exc:  # noqa: BLE001
            log_warning(f"Map theme cache failed: {exc}")
        self._theme_cache = dict(cache)
        self._theme_cache_dirty = False

    # ------------------------------------------------------------------ store
    def store(self, layer_ids: list[str], batch_id: Optional[str] = None, automatic: bool = False,
              feature_limit: Optional[int] = None) -> list[BinEntry]:
        """Snapshot the layers before they are removed. Raises on failure (caller aborts the removal).

        `feature_limit`: memory layers with more features keep only their definition, not their data.
        """
        batch_id = batch_id or uuid.uuid4().hex
        if self._theme_cache_dirty and not automatic:
            self._rebuild_theme_cache()   # safe here: the layers are not being removed yet
        project = self.project
        root = project.layerTreeRoot()
        stored: list[BinEntry] = []
        self._removal_no += 1
        for lid in layer_ids:
            layer = project.mapLayer(lid)
            if layer is None:
                continue
            entry_id = uuid.uuid4().hex
            folder = os.path.join(self._dir(), entry_id)
            os.makedirs(folder, exist_ok=True)
            node = root.findLayer(lid)
            if node is not None:
                export_nodes = [node]
                position = self._position(node)
            else:
                export_nodes = [QgsLayerTreeLayer(layer)]
                position = self._pending_positions.get(lid)
                if position is None:
                    position = {"group_path": [], "index": 0, "in_tree": False}
            self._pending_positions.pop(lid, None)
            qlr = os.path.join(folder, "layer.qlr")
            res = QgsLayerDefinition.exportLayerDefinition(qlr, export_nodes)
            ok, msg = (res if isinstance(res, tuple) else (res, ""))
            if not ok:
                raise RuntimeError(tr("A(z) {n} réteg nem menthető a lomtárba: {m}").format(n=layer.name(), m=msg))
            entry = BinEntry(
                entry_id=entry_id,
                batch_id=batch_id,
                layer_id=lid,
                name=layer.name(),
                badges=classify(layer, project),
                deleted_at=datetime.now(),
                qlr_path=qlr,
                layer_xml=_layer_xml(layer),
                is_memory=layer.providerType() == "memory",
                automatic=automatic,
                **position,
            )
            if entry.is_memory and isinstance(layer, QgsVectorLayer):
                self._store_memory_data(entry, layer, folder, feature_limit)
            self._store_project_state(entry, lid)
            stored.append(entry)
        self.entries.extend(stored)
        self._evict()
        self.changed.emit()
        return stored

    @staticmethod
    def _store_memory_data(entry: BinEntry, layer: QgsVectorLayer, folder: str, feature_limit: Optional[int]) -> None:
        entry.subset = layer.subsetString()
        layer = all_features(layer)
        entry.feature_count = layer.featureCount()
        if feature_limit is not None and entry.feature_count > feature_limit:
            entry.data_skipped = True
            return
        gpkg = os.path.join(folder, "data.gpkg")
        ok, msg = write_vector_copy(layer, gpkg)
        if ok:
            entry.data_path = gpkg
        elif feature_limit is None or entry.feature_count <= feature_limit:
            log_warning(f"GeoPackage copy of '{layer.name()}' failed ({msg}), keeping an in-memory copy")
            entry.data_layer = layer.materialize(QgsFeatureRequest())

    def _store_project_state(self, entry: BinEntry, lid: str) -> None:
        """What QGIS discards together with the layer. Each part is optional: failures are only logged."""
        project = self.project
        try:
            for rel in project.relationManager().relations().values():
                if lid in (rel.referencingLayerId(), rel.referencedLayerId()):
                    entry.relations.append(QgsRelation(rel))
        except Exception as exc:  # noqa: BLE001
            log_warning(f"Relation snapshot failed: {exc}")
        for other in project.mapLayers().values():
            if other.id() == lid:
                continue
            try:
                if isinstance(other, QgsVectorLayer):
                    for join in other.vectorJoins():
                        if join.joinLayerId() == lid:
                            entry.joins.append((other.id(), QgsVectorLayerJoinInfo(join)))
                    if other.providerType() == "virtual" and mentions(other, lid, entry.name):
                        entry.virtual_dependents.append(other.id())
                group_cls = getattr(qcore, "QgsGroupLayer", None)
                if group_cls is not None and isinstance(other, group_cls):
                    children = [c.id() for c in other.childLayers() if c is not None]
                    if lid in children:
                        entry.group_layers.append((other.id(), children.index(lid)))
            except Exception as exc:  # noqa: BLE001
                log_warning(f"Snapshot of references from '{other.name()}' failed: {exc}")
        profile_cls = getattr(qcore, "QgsLayoutItemElevationProfile", None)   # QGIS >= 3.30
        try:
            for layout in project.layoutManager().printLayouts():
                for item in layout.items():
                    if (isinstance(item, qcore.QgsLayoutItemMap) and item.keepLayerSet()) or (
                            profile_cls is not None and isinstance(item, profile_cls)):
                        ids = [lyr.id() for lyr in item.layers() if lyr is not None]
                        if lid in ids:
                            entry.layout_maps.append((layout.name(), item.uuid(), ids.index(lid)))
                coverage = layout.atlas().coverageLayer()
                if coverage is not None and coverage.id() == lid:
                    entry.atlases.append((layout.name(), layout.atlas().enabled()))
                for table in layout.multiFrames():
                    if (isinstance(table, qcore.QgsLayoutItemAttributeTable) and table.vectorLayer() is not None
                            and table.vectorLayer().id() == lid):
                        entry.tables.append((layout.name(), table.uuid(), list(table.columns()),
                                             list(table.sortColumns())))
        except Exception as exc:  # noqa: BLE001
            log_warning(f"Layout snapshot failed: {exc}")
        try:
            layer = project.mapLayer(lid)
            for group in project.layerTreeRoot().findGroups(True):
                if group.groupLayer() is not None and group.groupLayer().id() == lid:
                    path, indices = group_path_of(group), group_indices_of(group)
                    entry.tree_group = (path + [group.name()],
                                        indices + [group.parent().children().index(group)])
            if isinstance(layer, QgsVectorLayer):
                if layer in project.snappingConfig().individualLayerSettings():
                    entry.snapping = project.snappingConfig().individualLayerSettings(layer)
                entry.avoid_intersections = layer in project.avoidIntersectionsLayers()
            terrain = project.elevationProperties().terrainProvider()
            if terrain is not None and hasattr(terrain, "layer"):
                entry.terrain = terrain.layer() is not None and terrain.layer().id() == lid
        except Exception as exc:  # noqa: BLE001
            log_warning(f"Project settings snapshot failed: {exc}")
        entry.themes = list(self._theme_cache.get(lid, []))

    def _evict(self) -> None:
        """Drop the oldest removals, always a whole batch at a time (a half batch cannot be undone well)."""
        limit = max(1, int(self.max_entries or DEFAULT_MAX_ENTRIES))
        while len(self.entries) > limit:
            oldest = min(self.entries, key=lambda e: e.deleted_at)
            newest = max(self.entries, key=lambda e: e.deleted_at)
            if oldest.batch_id == newest.batch_id:
                break   # a single removal bigger than the limit is kept whole
            for entry in [e for e in self.entries if e.batch_id == oldest.batch_id]:
                self.entries.remove(entry)
                self._delete_files(entry)

    # ------------------------------------------------------------------ restore
    def _ensure_group(self, path: list[str], indices: Optional[list[int]] = None,
                      states: Optional[list[tuple]] = None) -> QgsLayerTreeGroup:
        """Find the group path, recreating missing groups at their original position."""
        group = self.project.layerTreeRoot()
        for level, name in enumerate(path):
            child = None
            same_name = [c for c in group.children() if isinstance(c, QgsLayerTreeGroup) and c.name() == name]
            if same_name:
                child = same_name[0]
                if len(same_name) > 1 and indices and level < len(indices) and indices[level] < len(group.children()):
                    original = group.children()[indices[level]]
                    if original in same_name:
                        child = original
            if child is None:
                if indices and level < len(indices):
                    child = group.insertGroup(min(indices[level], len(group.children())), name)
                else:
                    child = group.addGroup(name)
                if states and level < len(states):
                    checked, expanded, exclusive = states[level]
                    child.setIsMutuallyExclusive(exclusive)
                    child.setItemVisibilityChecked(checked)
                    child.setExpanded(expanded)
            group = child
        return group

    def restore(self, entry_ids: list[str]) -> RestoreResult:
        result = RestoreResult()
        by_id = {e.entry_id: e for e in self.entries}
        # the last removal first, and top to bottom within a removal, so positions are reproduced
        todo = sorted((by_id[i] for i in entry_ids if i in by_id),
                      key=lambda e: (-e.removal_no, [*e.group_indices, e.index]))
        from . import locks
        locked = locks.locked_ids(self.project)
        done: list[tuple[BinEntry, Any]] = []
        # 1. layers first, so references between restored layers can be rebuilt afterwards
        added = self._read_layers(todo)
        for entry in todo:
            try:
                layer = self._restore_layer(entry, project_layer=added.get(entry.layer_id), result=result)
                result.restored.append(layer.id())
                if layer.id() != entry.layer_id:
                    result.new_ids[entry.layer_id] = layer.id()
                if entry.layer_id in locked:
                    # keep the personal lock on the restored layer (its id may have changed)
                    locks.set_locked([layer.id()], True, self.project)
                done.append((entry, layer))
            except Exception as exc:  # noqa: BLE001
                result.errors.append(tr("{n}: {e}").format(n=entry.name, e=exc))
        # 2. project state that pointed to the layers
        for entry, layer in done:
            self._restore_project_state(entry, layer, result)
            self.entries.remove(entry)
            self._delete_files(entry)
        self._restore_layer_order(done)
        self._reload_virtual_layers({result.new_ids.get(vid, vid) for entry, _layer in done
                                     for vid in entry.virtual_dependents})
        if result.new_ids:
            result.notes.append(tr("Néhány réteg új azonosítót kapott; az ezekre mutató hivatkozások egy része "
                                   "nem állt vissza."))
        self._invalidate_theme_cache()
        self.changed.emit()
        return result

    def _read_layers(self, entries: list[BinEntry]) -> dict[str, Any]:
        """Add the layers to the project from their saved XML, with their original id. Returns them by id."""
        project = self.project
        added: dict[str, Any] = {}
        # the layers are put into the layer tree afterwards, at their original position
        bridge = project.layerTreeRegistryBridge()
        enabled = bridge.isEnabled()
        bridge.setEnabled(False)
        try:
            # virtual layers last: they can only be loaded once their sources are there
            for entry in sorted(entries, key=lambda e: '>virtual</provider>' in e.layer_xml):
                if not entry.layer_xml or project.mapLayer(entry.layer_id) is not None:
                    continue
                doc = QDomDocument("qgis")
                doc.setContent(entry.layer_xml)
                try:
                    # False for a layer with an unavailable source too, although that one is added as well
                    project.readLayer(doc.documentElement())
                except Exception as exc:  # noqa: BLE001
                    log_warning(f"readLayer failed for '{entry.name}': {exc}")
                if project.mapLayer(entry.layer_id) is not None:
                    added[entry.layer_id] = project.mapLayer(entry.layer_id)
            for layer in added.values():
                layer.resolveReferences(project)   # children of a group layer
        finally:
            bridge.setEnabled(enabled)
        return added

    def _restore_layer(self, entry: BinEntry, project_layer, result: RestoreResult):
        layer = project_layer
        node = self.project.layerTreeRoot().findLayer(entry.layer_id) if layer is not None else None
        if layer is None or entry.in_tree:
            group = self._ensure_group(entry.group_path, entry.group_indices, entry.group_states)
            # a) same id from the saved layer XML
            if layer is not None and node is None:
                node = group.insertLayer(max(0, min(entry.index, len(group.children()))), layer)
            # b) fallback: the QLR (QGIS may assign a new id)
            elif layer is None:
                node = self._load_qlr(entry, group)
                layer = node.layer()
        if layer is None:
            raise RuntimeError(tr("a visszaállított réteg érvénytelen"))
        if node is not None:
            node.setItemVisibilityChecked(entry.visible)
            for key, value in entry.node_properties.items():
                node.setCustomProperty(key, value)
            node.setExpanded(entry.expanded)
        if entry.is_memory and isinstance(layer, QgsVectorLayer):
            if entry.data_skipped:
                result.notes.append(tr("{n}: a memóriaréteg túl nagy volt, ezért csak a definíciója állt vissza, "
                                       "az adatai nem.").format(n=entry.name))
            else:
                self._restore_memory_data(entry, layer, result)
            if entry.subset:
                layer.setSubsetString(entry.subset)
        return layer

    def _load_qlr(self, entry: BinEntry, group: QgsLayerTreeGroup) -> QgsLayerTreeLayer:
        before = {n.layerId() for n in group.findLayers()}
        res = QgsLayerDefinition.loadLayerDefinition(entry.qlr_path, self.project, group)
        ok, msg = (res if isinstance(res, tuple) else (res, ""))
        if not ok:
            raise RuntimeError(msg or tr("a rétegdefiníció nem tölthető be"))
        new_nodes = [n for n in group.findLayers() if n.layerId() not in before]
        if not new_nodes:
            raise RuntimeError(tr("a visszaállított réteg nem található"))
        node = new_nodes[0]
        # move to the original position
        parent = node.parent()
        others = [c for c in group.children() if c != node]
        index = max(0, min(entry.index, len(others)))
        if parent is not group or group.children().index(node) != index:
            clone = node.clone()
            group.insertChildNode(group.children().index(others[index]) if index < len(others) else -1, clone)
            parent.removeChildNode(node)
            node = clone
        return node

    def _restore_layer_order(self, done: list) -> None:
        """Put the layers back to their place in the custom layer order (QGIS adds them at the end)."""
        root = self.project.layerTreeRoot()
        if not root.hasCustomLayerOrder():
            return
        for entry, layer in sorted(done, key=lambda d: (-d[0].removal_no, d[0].order_index)):
            order = list(root.customLayerOrder())
            if entry.order_index >= 0 and layer in order:
                order.remove(layer)
                order.insert(min(entry.order_index, len(order)), layer)
                root.setCustomLayerOrder(order)

    def _reload_virtual_layers(self, layer_ids: set) -> None:
        """Reload virtual layers whose source came back, the ones used by other virtual layers first."""
        waiting = [lyr for lyr in map(self.project.mapLayer, layer_ids) if isinstance(lyr, QgsVectorLayer)]
        while waiting:
            vlayer = next((v for v in waiting
                           if not any(mentions(v, o.id(), o.name()) for o in waiting if o is not v)), waiting[0])
            waiting.remove(vlayer)
            try:
                vlayer.setDataSource(vlayer.source(), vlayer.name(), vlayer.providerType())
                vlayer.triggerRepaint()
            except Exception as exc:  # noqa: BLE001
                log_warning(f"Virtual layer reload failed: {exc}")

    def _restore_project_state(self, entry: BinEntry, layer, result: RestoreResult) -> None:
        project = self.project
        lid = layer.id()
        old = entry.layer_id

        def fix(layer_id: str) -> str:
            return lid if layer_id == old else result.new_ids.get(layer_id, layer_id)

        rm = project.relationManager()
        for rel in entry.relations:
            try:
                # not rm.relation(id): QGIS crashes on it when the id is gone and a polymorphic relation exists
                if rel.id() in rm.relations():
                    continue
                new_rel = QgsRelation(rel)
                new_rel.setReferencingLayer(fix(rel.referencingLayerId()))
                new_rel.setReferencedLayer(fix(rel.referencedLayerId()))
                if project.mapLayer(new_rel.referencingLayerId()) and project.mapLayer(new_rel.referencedLayerId()):
                    rm.addRelation(new_rel)
            except Exception as exc:  # noqa: BLE001
                log_warning(f"Relation restore failed: {exc}")
        try:
            # QGIS keeps a polymorphic relation when its child layer is removed, but as an invalid one
            for rel in rm.polymorphicRelations().values():
                if rel.referencingLayerId() == old and not rel.isValid():
                    new_rel = QgsPolymorphicRelation(rel)
                    new_rel.setReferencingLayer(lid)
                    rm.addPolymorphicRelation(new_rel)
        except Exception as exc:  # noqa: BLE001
            log_warning(f"Polymorphic relation restore failed: {exc}")
        for dep_id, join in entry.joins:
            dep = project.mapLayer(fix(dep_id))
            if not isinstance(dep, QgsVectorLayer):
                continue
            try:
                if any(j.joinLayerId() == lid for j in dep.vectorJoins()):
                    continue
                info = QgsVectorLayerJoinInfo(join)
                info.setJoinLayer(layer)
                dep.addJoin(info)
            except Exception as exc:  # noqa: BLE001
                log_warning(f"Join restore failed: {exc}")
        coll = project.mapThemeCollection()
        for theme, values in entry.themes:
            try:
                if not coll.hasMapTheme(theme):
                    continue
                state = coll.mapThemeState(theme)
                records = list(state.layerRecords())
                if any(r.layer() is not None and r.layer().id() == lid for r in records):
                    continue
                rec = QgsMapThemeCollection.MapThemeLayerRecord(layer)
                for name, value in values.items():
                    try:
                        setattr(rec, name, value)
                    except Exception:  # noqa: BLE001
                        pass
                records.append(rec)
                state.setLayerRecords(records)
                coll.update(theme, state)
            except Exception as exc:  # noqa: BLE001
                log_warning(f"Map theme restore failed: {exc}")
        for layout_name, item_uuid, idx in entry.layout_maps:
            try:
                layout = project.layoutManager().layoutByName(layout_name)
                item = layout.itemByUuid(item_uuid) if layout is not None else None
                if item is None:
                    continue
                layers = [lyr for lyr in item.layers() if lyr is not None]
                if layer not in layers:
                    layers.insert(min(idx, len(layers)), layer)
                    item.setLayers(layers)
                    item.refresh()
            except Exception as exc:  # noqa: BLE001
                log_warning(f"Layout restore failed: {exc}")
        self._restore_layout_uses(entry, layer)
        self._restore_project_settings(entry, layer)
        for group_id, idx in entry.group_layers:
            try:
                group_layer = project.mapLayer(fix(group_id))
                if group_layer is None:
                    continue
                children = [c for c in group_layer.childLayers() if c is not None]
                if layer not in children:
                    children.insert(min(idx, len(children)), layer)
                    group_layer.setChildLayers(children)
            except Exception as exc:  # noqa: BLE001
                log_warning(f"Group layer restore failed: {exc}")
        if entry.tree_group is not None:
            try:
                self._ensure_group(*entry.tree_group).setGroupLayer(layer)
            except Exception as exc:  # noqa: BLE001
                log_warning(f"Rendering the group as a layer could not be restored: {exc}")

    def _restore_layout_uses(self, entry: BinEntry, layer) -> None:
        """Atlas coverage, attribute tables and the entries of manually edited legends."""
        manager = self.project.layoutManager()
        try:
            for layout_name, enabled in entry.atlases:
                layout = manager.layoutByName(layout_name)
                if layout is not None and layout.atlas().coverageLayer() is None:
                    layout.atlas().setCoverageLayer(layer)
                    layout.atlas().setEnabled(enabled)
            for layout_name, uuid_, columns, sort_columns in entry.tables:
                layout = manager.layoutByName(layout_name)
                table = layout.multiFrameByUuid(uuid_) if layout is not None else None
                if table is not None and table.vectorLayer() is None:
                    table.setVectorLayer(layer)
                    table.setColumns(columns)
                    table.setSortColumns(sort_columns)
                    table.refresh()
            for layout in manager.printLayouts():
                for item in layout.items():
                    if isinstance(item, qcore.QgsLayoutItemLegend) and not item.autoUpdateModel():
                        # QGIS keeps the entry of a removed layer there, but without the layer
                        root = item.model().rootGroup()
                        if any(n.layer() is None and n.layerId() == layer.id() for n in root.findLayers()):
                            root.resolveReferences(self.project)
                            item.updateLegend()
        except Exception as exc:  # noqa: BLE001
            log_warning(f"Layout restore failed: {exc}")

    def _restore_project_settings(self, entry: BinEntry, layer) -> None:
        project = self.project
        try:
            if entry.snapping is not None:
                config = project.snappingConfig()
                config.setIndividualLayerSettings(layer, entry.snapping)
                project.setSnappingConfig(config)
            if entry.avoid_intersections and layer not in project.avoidIntersectionsLayers():
                project.setAvoidIntersectionsLayers(project.avoidIntersectionsLayers() + [layer])
            if entry.terrain:
                terrain = project.elevationProperties().terrainProvider()
                if terrain is not None and hasattr(terrain, "layer") and terrain.layer() is None:
                    terrain = terrain.clone()
                    terrain.setLayer(layer)
                    project.elevationProperties().setTerrainProvider(terrain)
        except Exception as exc:  # noqa: BLE001
            log_warning(f"Project settings restore failed: {exc}")

    @staticmethod
    def _restore_memory_data(entry: BinEntry, layer: QgsVectorLayer, result: RestoreResult) -> None:
        if layer.featureCount() >= entry.feature_count and entry.feature_count > 0:
            return  # the definition already carried the features
        if entry.feature_count == 0:
            return
        source: Optional[QgsVectorLayer] = entry.data_layer
        if source is None and entry.data_path:
            source = QgsVectorLayer(f"{entry.data_path}|layername=data", "restore", "ogr")
        if source is None or not source.isValid():
            result.errors.append(tr("{n}: a memóriaréteg adatai nem állíthatók vissza").format(n=entry.name))
            return
        fields = layer.fields()
        mapping = [(fields.indexOf(f.name()), i) for i, f in enumerate(source.fields()) if fields.indexOf(f.name()) >= 0]
        features = []
        for src in source.getFeatures():
            feat = QgsFeature(fields)
            if src.hasGeometry() and not src.geometry().isEmpty():   # GeoPackage stores no geometry as empty
                feat.setGeometry(src.geometry())
            attrs = [None] * fields.count()
            for dst_idx, src_idx in mapping:
                attrs[dst_idx] = src.attribute(src_idx)
            feat.setAttributes(attrs)
            features.append(feat)
        if features:
            ok = layer.dataProvider().addFeatures(features)
            ok = ok[0] if isinstance(ok, tuple) else ok
            if not ok:
                result.errors.append(tr("{n}: a memóriaréteg adatainak visszatöltése sikertelen").format(n=entry.name))
            layer.updateExtents()
            layer.triggerRepaint()

    # ------------------------------------------------------------------
    def discard(self, entry_ids: list[str]) -> None:
        keep = []
        for entry in self.entries:
            if entry.entry_id in entry_ids:
                self._delete_files(entry)
            else:
                keep.append(entry)
        self.entries = keep
        self.changed.emit()

    def clear(self) -> None:
        for entry in self.entries:
            self._delete_files(entry)
        self.entries = []
        self._pending_positions.clear()
        self.changed.emit()

    def batch(self, batch_id: str) -> list[BinEntry]:
        return [e for e in self.entries if e.batch_id == batch_id]

    @staticmethod
    def _delete_files(entry: BinEntry) -> None:
        entry.data_layer = None
        folder = os.path.dirname(entry.qlr_path)
        shutil.rmtree(folder, ignore_errors=True)
