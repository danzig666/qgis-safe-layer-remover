"""What an undo has to bring back besides the layer, and that nothing is removed without the user's consent."""

import os
import tempfile
import unittest
from unittest import mock

import utilities  # noqa: F401
from utilities import analyze, mk, new_project

from qgis.core import (
    QgsFeature,
    QgsGeometry,
    QgsLayoutFrame,
    QgsLayoutItemAttributeTable,
    QgsLayoutItemElevationProfile,
    QgsLayoutItemLegend,
    QgsLayoutItemMap,
    QgsPalLayerSettings,
    QgsPrintLayout,
    QgsProject,
    QgsRasterDemTerrainProvider,
    QgsRasterLayer,
    QgsTolerance,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
)
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import QApplication, QDialog, QMessageBox

from safe_layer_remover.core import settings as plugin_settings
from safe_layer_remover.core.analyzer import DependencyAnalyzer
from safe_layer_remover.core.model import Status
from safe_layer_remover.core.recycle_bin import RecycleBin, write_vector_copy
from safe_layer_remover.core.remover import LayerRemover, RemovalOptions
from safe_layer_remover.ui import confirm_dialog, dock
from test_detectors import add_join, add_relation
from test_remover import fill
from test_undo import reset_settings, start_plugin


def add_to(group, *names):
    layers = []
    for name in names:
        layer = mk(name, add=False)
        QgsProject.instance().addMapLayer(layer, False)
        group.addLayer(layer)
        layers.append(layer)
    return layers


def tree(group):
    return [(c.name(), tree(c)) if hasattr(c, "addGroup") else c.name() for c in group.children()]


class UndoDetailsTest(unittest.TestCase):
    def setUp(self):
        new_project()
        self.project = QgsProject.instance()
        self.root = self.project.layerTreeRoot()

    def _remove(self, *layers, **options):
        self.bin = RecycleBin(self.project)
        self.bin.start_tracking()
        self.addCleanup(self.bin.stop_tracking)
        remover = LayerRemover(DependencyAnalyzer(self.project, settings=dict(plugin_settings.DEFAULTS)), self.bin)
        with mock.patch.object(type(remover.recheck(["x"])[1]), "is_safe", lambda *args: True):
            outcome = remover.remove([lyr.id() for lyr in layers], RemovalOptions(**options))
        self.assertTrue(outcome.ok, outcome.message)

    def _undo(self):
        result = self.bin.restore([e.entry_id for e in self.bin.entries])
        self.assertEqual(result.errors, [])
        self.assertEqual(result.new_ids, {})
        return result

    def test_position_at_the_top_level(self):
        add_to(self.root, *"ABCDE")
        for names in ("B", "E", "BCE", "DA"):
            self._remove(*[self.project.mapLayersByName(n)[0] for n in names])
            self._undo()
            self.assertEqual(tree(self.root), list("ABCDE"), names)

    def test_position_after_several_removals(self):
        add_to(self.root, *"ABCDE")
        recycle_bin = RecycleBin(self.project)
        recycle_bin.start_tracking()
        self.addCleanup(recycle_bin.stop_tracking)
        for name in "BCD":
            layer_id = self.project.mapLayersByName(name)[0].id()
            recycle_bin.store([layer_id])
            self.project.removeMapLayer(layer_id)
        self.assertEqual(tree(self.root), ["A", "E"])
        recycle_bin.restore([e.entry_id for e in recycle_bin.entries])
        self.assertEqual(tree(self.root), list("ABCDE"))

    def test_position_in_nested_groups(self):
        outer = self.root.addGroup("Outer")
        inner = outer.addGroup("Inner")
        group = self.root.addGroup("G")
        layers = add_to(inner, "i") + add_to(group, "g") + add_to(self.root, "x", "y")
        before = tree(self.root)
        self._remove(*layers[:3], remove_empty_groups=True)
        self.assertEqual(tree(self.root), ["y"])
        self._undo()
        self.assertEqual(tree(self.root), before)

    def test_groups_with_the_same_name(self):
        add_to(self.root.addGroup("G"), "a")
        layer = add_to(self.root.addGroup("G"), "b", "c")[0]
        before = tree(self.root)
        self._remove(layer)
        self._undo()
        self.assertEqual(tree(self.root), before)

    def test_recreated_group_stays_hidden_and_collapsed(self):
        group = self.root.addGroup("Hidden")
        layer = add_to(group, "a")[0]
        layer_id = layer.id()
        group.setItemVisibilityChecked(False)
        group.setExpanded(False)
        self._remove(layer, remove_empty_groups=True)
        self.assertIsNone(self.root.findGroup("Hidden"))
        self._undo()
        group = self.root.findGroup("Hidden")
        self.assertFalse(group.itemVisibilityChecked())
        self.assertFalse(group.isExpanded())
        self.assertFalse(self.root.findLayer(layer_id).isVisible())

    def test_layer_node_settings_and_layer_order(self):
        layers = add_to(self.root, *"ABCD")
        node = self.root.findLayer(layers[1].id())
        node.setCustomProperty("showFeatureCount", 1)
        node.setExpanded(False)
        self.root.setHasCustomLayerOrder(True)
        self.root.setCustomLayerOrder([layers[i] for i in (3, 1, 0, 2)])
        layer_id = layers[1].id()
        self._remove(layers[1])
        self._undo()
        node = self.root.findLayer(layer_id)
        self.assertEqual(int(node.customProperty("showFeatureCount", 0)), 1)
        self.assertFalse(node.isExpanded())
        self.assertEqual([lyr.name() for lyr in self.root.customLayerOrder()], list("DBAC"))

    def test_layer_outside_the_layers_panel(self):
        layer = mk("helper", add=False)
        self.project.addMapLayer(layer, False)
        layer_id = layer.id()
        self._remove(layer)
        self._undo()
        self.assertIsNotNone(self.project.mapLayer(layer_id))
        self.assertIsNone(self.root.findLayer(layer_id))

    def test_filtered_memory_layer_keeps_every_feature(self):
        layer = mk("A")
        fill(layer, 10)
        self.assertTrue(layer.setSubsetString('"id" < 3'))
        shown, layer_id = layer.featureCount(), layer.id()
        self.assertLess(shown, 10)
        path = os.path.join(tempfile.mkdtemp(), "copy.gpkg")
        self.assertTrue(write_vector_copy(layer, path)[0])
        self.assertEqual(QgsVectorLayer(path, "copy", "ogr").featureCount(), 10)
        self.assertEqual(layer.featureCount(), shown, "the layer itself is not changed")
        self._remove(layer)
        self._undo()
        layer = self.project.mapLayer(layer_id)
        self.assertEqual(layer.subsetString(), '"id" < 3')
        self.assertEqual(layer.featureCount(), shown)
        layer.setSubsetString("")
        self.assertEqual(layer.featureCount(), 10)

    def test_filtered_memory_layer_removed_while_edited(self):
        layer = mk("A")
        fill(layer, 10)
        layer.setSubsetString('"id" < 3')
        shown, layer_id = layer.featureCount(), layer.id()
        layer.startEditing()
        feature = QgsFeature(layer.fields())
        feature.setAttribute("id", 1)
        layer.addFeature(feature)
        recycle_bin = RecycleBin(self.project)
        recycle_bin.store([layer_id])
        self.assertEqual((layer.featureCount(), layer.subsetString()), (shown + 1, '"id" < 3'))
        self.project.removeMapLayer(layer_id)
        recycle_bin.restore([e.entry_id for e in recycle_bin.entries])
        layer = self.project.mapLayer(layer_id)
        layer.setSubsetString("")
        self.assertEqual(layer.featureCount(), 11)

    def test_feature_without_geometry(self):
        layer = QgsVectorLayer("Polygon?crs=EPSG:23700&field=id:integer", "A", "memory")
        self.project.addMapLayer(layer)
        layer_id = layer.id()
        feature = QgsFeature(layer.fields())
        shape = QgsFeature(layer.fields())
        shape.setGeometry(QgsGeometry.fromWkt("Polygon ((0 0, 1 0, 1 1, 0 0))"))
        layer.dataProvider().addFeatures([feature, shape])
        self._remove(layer)
        self._undo()
        features = list(self.project.mapLayer(layer_id).getFeatures())
        self.assertEqual([f.hasGeometry() for f in features], [False, True])

    def test_elevation_profile_and_terrain(self):
        a, b = mk("a"), mk("b")
        layout = QgsPrintLayout(self.project)
        layout.initializeDefaults()
        layout.setName("L")
        self.project.layoutManager().addLayout(layout)
        profile = QgsLayoutItemElevationProfile(layout)
        profile.setLayers([a, b])
        layout.addLayoutItem(profile)
        path = os.path.join(tempfile.mkdtemp(), "dem.asc")
        with open(path, "w", encoding="ascii") as handle:
            handle.write("ncols 2\nnrows 2\nxllcorner 0\nyllcorner 0\ncellsize 1\n1 2\n3 4\n")
        dem = QgsRasterLayer(path, "dem")
        self.project.addMapLayer(dem)
        dem_id = dem.id()
        terrain = QgsRasterDemTerrainProvider()
        terrain.setLayer(dem)
        self.project.elevationProperties().setTerrainProvider(terrain)
        self._remove(a, dem)
        self._undo()
        self.assertEqual([lyr.name() for lyr in profile.layers()], ["a", "b"])
        self.assertEqual(self.project.elevationProperties().terrainProvider().layer().id(), dem_id)

    def test_layer_with_a_missing_source(self):
        layer = QgsVectorLayer("/nowhere/missing.gpkg|layername=x", "broken", "ogr")
        self.project.addMapLayer(layer)
        layer_id = layer.id()
        mk("other")
        self._remove(layer)
        self._undo()
        self.assertEqual(len(self.project.mapLayers()), 2)
        self.assertIsNotNone(self.root.findLayer(layer_id))

    def test_group_rendered_as_a_layer(self):
        from qgis.core import QgsCoordinateTransformContext, QgsGroupLayer
        group = self.root.addGroup("G")
        a, b = add_to(group, "a", "b")
        a_id = a.id()
        layer = group.convertToGroupLayer(QgsGroupLayer.LayerOptions(QgsCoordinateTransformContext()))
        self.project.addMapLayer(layer, False)
        group.setGroupLayer(layer)
        layer_id = layer.id()
        before = tree(self.root)
        self._remove(a, layer)
        self._undo()
        self.assertEqual(tree(self.root), before)
        self.assertEqual(self.root.findGroup("G").groupLayer().id(), layer_id)
        self.assertEqual({c.id() for c in self.project.mapLayer(layer_id).childLayers()}, {a_id, b.id()})

    def test_layout_atlas_table_and_legend(self):
        a, _b = mk("a"), mk("b")
        layout = QgsPrintLayout(self.project)
        layout.initializeDefaults()
        layout.setName("L")
        self.project.layoutManager().addLayout(layout)
        layout.atlas().setCoverageLayer(a)
        layout.atlas().setEnabled(True)
        layout_map = QgsLayoutItemMap(layout)
        layout.addLayoutItem(layout_map)
        legend = QgsLayoutItemLegend(layout)
        layout.addLayoutItem(legend)
        legend.setAutoUpdateModel(False)
        table = QgsLayoutItemAttributeTable.create(layout)
        layout.addMultiFrame(table)
        table.addFrame(QgsLayoutFrame(layout, table))
        table.setVectorLayer(a)
        table.setColumns(table.columns()[:1])
        layer_id = a.id()
        self._remove(a)
        self._undo()
        self.assertEqual(layout.atlas().coverageLayer().id(), layer_id)
        self.assertTrue(layout.atlas().enabled())
        self.assertEqual(table.vectorLayer().id(), layer_id)
        self.assertEqual([c.attribute() for c in table.columns()], ["id"])
        node = [n for n in legend.model().rootGroup().findLayers() if n.layerId() == layer_id][0]
        self.assertIsNotNone(node.layer())

    def test_snapping_and_avoid_overlap(self):
        a = mk("a", "Polygon")
        b = mk("b", "Polygon")
        config = self.project.snappingConfig()
        settings = config.individualLayerSettings(a)
        settings.setEnabled(True)
        settings.setTolerance(33)
        settings.setUnits(QgsTolerance.UnitType.Pixels)
        config.setIndividualLayerSettings(a, settings)
        self.project.setSnappingConfig(config)
        self.project.setAvoidIntersectionsLayers([a, b])
        layer_id = a.id()
        self._remove(a)
        self._undo()
        settings = self.project.snappingConfig().individualLayerSettings(self.project.mapLayer(layer_id))
        self.assertTrue(settings.enabled())
        self.assertEqual(settings.tolerance(), 33)
        self.assertEqual({lyr.name() for lyr in self.project.avoidIntersectionsLayers()}, {"a", "b"})

    def test_virtual_layers_work_again(self):
        source = mk("Source layer")
        fill(source, 3)
        by_name = QgsVectorLayer("?query=SELECT * FROM %22Source layer%22", "by name", "virtual")
        by_id = QgsVectorLayer(f"?layer_ref={source.id()}:q&query=SELECT * FROM q", "by id", "virtual")
        self.project.addMapLayers([by_name, by_id])
        chained = QgsVectorLayer(f"?layer_ref={by_id.id()}:q&query=SELECT * FROM q", "chained", "virtual")
        self.project.addMapLayer(chained)
        self.assertEqual([len(list(v.getFeatures())) for v in (by_name, by_id, chained)], [3, 3, 3])
        ids = [v.id() for v in (by_name, by_id, chained)]
        self._remove(source)
        self._undo()
        self.assertEqual([len(list(self.project.mapLayer(i).getFeatures())) for i in ids], [3, 3, 3])
        self._remove(self.project.mapLayersByName("Source layer")[0], *[self.project.mapLayer(i) for i in ids])
        self.assertFalse(self.project.mapLayers())
        self._undo()
        self.assertEqual(len(self.project.mapLayers()), 4)
        self.assertEqual([len(list(self.project.mapLayer(i).getFeatures())) for i in ids], [3, 3, 3])

    def test_relation_next_to_a_polymorphic_relation(self):
        """QGIS crashes when a relation that was just removed is looked up by its id."""
        from qgis.core import QgsPolymorphicRelation
        child, parent, other = mk("child"), mk("parent"), mk("other")
        relation = QgsPolymorphicRelation()
        relation.setId("poly")
        relation.setName("poly")
        relation.setReferencingLayer(child.id())
        relation.setReferencedLayerField("hrsz")
        relation.setReferencedLayerExpression("@layer_id")
        relation.setReferencedLayerIds([parent.id(), other.id()])
        relation.addFieldPair("id", "id")
        self.project.relationManager().addPolymorphicRelation(relation)
        add_relation(child, parent, "rel")
        self._remove(parent)
        self._undo()
        self.assertIn("rel", self.project.relationManager().relations())
        self._remove(child)
        self._undo()
        self.assertIn("rel", self.project.relationManager().relations())
        self.assertTrue(self.project.relationManager().polymorphicRelation("poly").isValid())


class DetectionTest(unittest.TestCase):
    def setUp(self):
        new_project()

    def test_layer_functions(self):
        raster_path = os.path.join(tempfile.mkdtemp(), "dem.asc")
        with open(raster_path, "w", encoding="ascii") as handle:
            handle.write("ncols 2\nnrows 2\nxllcorner 0\nyllcorner 0\ncellsize 1\n1 2\n3 4\n")
        dem = QgsRasterLayer(raster_path, "dem")
        self.assertTrue(dem.isValid())
        QgsProject.instance().addMapLayer(dem)
        layer, other = mk("layer"), mk("other")
        for expression, target in (
            ("raster_value('dem', 1, $geometry)", dem),
            ("raster_statistic('dem', 1, 'max')", dem),
            ("raster_attributes('dem', 1, 3)", dem),
            ("num_selected('other')", other),
            ("is_selected('other', get_feature_by_id(@layer, 1))", other),
            ("display_expression('other', @feature)", other),
            ("is_feature_valid(layer:='other')", other),
            ("is_attribute_valid('id', layer:='other')", other),
        ):
            layer.setDisplayExpression(expression)
            self.assertEqual(analyze().infos[target.id()].status, Status.BLOCKED, expression)
        for expression in ("is_selected()", "is_selected(@feature)", "num_selected()", "is_feature_valid()",
                           "is_attribute_valid('id')", "display_expression(@layer, @feature)"):
            layer.setDisplayExpression(expression)
            infos = analyze().infos
            self.assertNotEqual(infos[other.id()].status, Status.BLOCKED, expression)
            self.assertFalse(infos[layer.id()].error, expression)

    def test_new_label_is_seen_before_the_removal(self):
        """QGIS sends no style signal when only the labels change."""
        layer, other = mk("layer"), mk("other")
        analyzer = DependencyAnalyzer(QgsProject.instance(), settings=dict(plugin_settings.DEFAULTS))
        remover = LayerRemover(analyzer, RecycleBin(QgsProject.instance()))
        self.assertTrue(remover.recheck([other.id()])[0])
        settings = QgsPalLayerSettings()
        settings.isExpression = True
        settings.fieldName = "aggregate('other', 'max', \"id\")"
        layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
        layer.setLabelsEnabled(True)
        self.assertTrue(remover.remove([other.id()]).aborted)
        self.assertEqual(len(QgsProject.instance().mapLayers()), 2)


class ConsentTest(unittest.TestCase):
    def setUp(self):
        new_project()
        self.plugin = start_plugin()
        self.addCleanup(reset_settings)
        self.addCleanup(self.plugin.unload)
        self.win = self.plugin.dock

    def _click(self, index):
        """A mouse click on a check box: anything that is not checked becomes checked."""
        state = Qt.CheckState(index.data(Qt.ItemDataRole.CheckStateRole))
        new = Qt.CheckState.Unchecked if state == Qt.CheckState.Checked else Qt.CheckState.Checked
        self.win.proxy.setData(index, new, Qt.ItemDataRole.CheckStateRole)

    def _checked(self):
        return sorted(QgsProject.instance().mapLayer(i).name() for i in self.win.model.checked_ids())

    def test_group_check_box_with_a_filter(self):
        add_to(QgsProject.instance().layerTreeRoot().addGroup("G"), "road_1", "road_2", "parcel")
        self.win.refresh()
        self.win.search.setText("road")
        self._click(self.win.proxy.index(0, 0))
        self.assertEqual(self._checked(), ["road_1", "road_2"])
        self._click(self.win.proxy.index(0, 0))
        self.assertEqual(self._checked(), [])

    def test_group_check_box_with_a_blocked_layer(self):
        a, b, _c = add_to(QgsProject.instance().layerTreeRoot().addGroup("G"), "a", "b", "c")
        add_join(a, b)
        self.win.refresh()
        self._click(self.win.proxy.index(0, 0))
        self.assertEqual(self._checked(), ["a", "c"])
        self._click(self.win.proxy.index(0, 0))
        self.assertEqual(self._checked(), [])

    def test_edits_are_discarded_only_after_the_confirmation(self):
        layer = mk("a")
        fill(layer, 2)
        layer.startEditing()
        layer.addFeature(QgsFeature(layer.fields()))
        self.win.refresh()
        with mock.patch.object(dock.QMessageBox, "exec", lambda box: QMessageBox.StandardButton.Discard):
            with mock.patch.object(dock.ConfirmDialog, "exec", lambda dlg: QDialog.DialogCode.Rejected):
                self.assertFalse(self.win.request_delete([layer.id()]))
            self.assertTrue(layer.isEditable())
            self.assertEqual(layer.featureCount(), 3)
            layer_id = layer.id()

            def accept(dlg):
                dlg.cb_memory.setChecked(False)
                return QDialog.DialogCode.Accepted
            with mock.patch.object(dock.ConfirmDialog, "exec", accept):
                self.assertTrue(self.win.request_delete([layer_id]))
        self.assertEqual(self.plugin.recycle_bin.entries[0].feature_count, 2)

    def test_saving_needs_a_folder(self):
        layer = mk("a")
        analysis = analyze()
        dlg = confirm_dialog.ConfirmDialog([layer.id()], analysis.evaluate({layer.id()}), analysis)
        dlg.cb_memory.setChecked(True)
        dlg.memory_dir.setText(" ")
        with mock.patch.object(confirm_dialog.QMessageBox, "warning") as warning:
            dlg.accept()
            self.assertTrue(warning.called)
            self.assertNotEqual(dlg.result(), QDialog.DialogCode.Accepted)
            dlg.cb_memory.setChecked(False)
            dlg.accept()
        self.assertEqual(dlg.result(), QDialog.DialogCode.Accepted)

    def test_refresh_keeps_the_active_layer_of_qgis(self):
        a, b = mk("a"), mk("b")
        view = mock.MagicMock()
        self.win.iface.layerTreeView.return_value = view
        view.currentLayer.return_value = b
        self.win.refresh()
        self.win.jump_to(a.id())
        view.setCurrentLayer.assert_called_once_with(a)       # the user chose a row
        view.setCurrentLayer.reset_mock()
        self.win.refresh()
        QApplication.processEvents()
        view.setCurrentLayer.assert_not_called()


if __name__ == "__main__":
    unittest.main()
