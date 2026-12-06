import unittest

from aif.protocol import (
    AIP_VERSION, Bounds, CoordinateSpace, InputEvent, KeyboardPayload, Modality,
    ObjectReference, Pose, Transform, schema,
)


class ProtocolTests(unittest.TestCase):
    def test_version_and_schema(self):
        self.assertEqual(AIP_VERSION, "aip.v1")
        value = schema()
        self.assertIn("TOUCH", value["modalities"])
        self.assertIn("GAZE_RAY", value["coordinate_spaces"])

    def test_transform_maps_device_to_world(self):
        transform = Transform.translation(10, 20, 0).multiply(Transform.scale(2, 2, 1))
        self.assertEqual(transform.apply_point((1, 1, 0)), (12.0, 22.0, 0.0))
        self.assertEqual(transform.apply_direction((1, 0, 0)), (2.0, 0.0, 0.0))

    def test_event_roundtrip_preserves_coordinate_space(self):
        event = InputEvent(
            session_id="s", device_id="d", modality=Modality.TOUCH,
            coordinate_space=CoordinateSpace.SCREEN,
            payload={"x": 12.0, "y": 8.0, "space": "SCREEN", "gesture": "tap"},
            payload_type="touch",
        )
        value = event.to_dict()
        self.assertEqual(value["coordinate_space"], "SCREEN")
        restored = InputEvent.from_dict(value)
        self.assertEqual(restored.modality, Modality.TOUCH)
        self.assertEqual(restored.coordinate_space, CoordinateSpace.SCREEN)
        self.assertEqual(restored.payload.x, 12.0)
        self.assertEqual(restored.event_id, event.event_id)

    def test_bounds_center(self):
        bounds = Bounds(x=10, y=20, width=100, height=50)
        self.assertEqual(bounds.center, (60.0, 45.0))
        self.assertTrue(bounds.contains(60, 45))
        self.assertFalse(bounds.contains(0, 0))

    def test_object_reference_roundtrip(self):
        ref = ObjectReference(kind="window", label="Terminal", uri="7",
                              bounds=Bounds(1, 2, 3, 4),
                              pose=Pose(position=(1, 2, 3)),
                              attributes={"focused": True})
        restored = ObjectReference.from_dict(ref.to_dict())
        self.assertEqual(restored.kind, "window")
        self.assertEqual(restored.uri, "7")
        self.assertEqual(restored.bounds.width, 3)
        self.assertTrue(restored.attributes["focused"])


if __name__ == "__main__":
    unittest.main()
