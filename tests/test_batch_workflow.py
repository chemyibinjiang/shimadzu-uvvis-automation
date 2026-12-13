from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from shimadzu_uvvis.storage_paths import student_storage_key
from types import MappingProxyType
from unittest.mock import patch

from shimadzu_uvvis.batch_workflow import (
    SpectrumBatchController,
    SpectrumBatchError,
)
from shimadzu_uvvis.client import (
    Feedback,
    LabSolutionsCommandError,
    LabSolutionsTimeoutError,
)
from shimadzu_uvvis.configuration import load_settings
from shimadzu_uvvis.mcp_server import build_uvvis_sample_batch_plan
from shimadzu_uvvis.results import SpectrumResultError
from shimadzu_uvvis.runtime_manager import RuntimeReady


class FakeSpectrumClient:
    def __init__(
        self,
        export_dir: Path,
        *,
        event_log: list[object] | None = None,
    ) -> None:
        self.export_dir = export_dir
        self.event_log = event_log
        self.commands: list[tuple[int, dict[str, object]]] = []
        self.data_file: Path | None = None
        self.sample_id: str | None = None
        self.wavelengths: list[float] = [500.0]
        self.time_course_interval_seconds = 60.0
        self.time_course_duration_seconds = 120.0
        self.fail_command: int | None = None
        self.reject_command: int | None = None
        self.missing_method_once = False
        self.already_connected = False
        self.fail_export = False

    def workflow_session(self):
        return nullcontext()

    def send_command(self, command: int, **parameters: object) -> Feedback:
        self.commands.append((command, dict(parameters)))
        if self.event_log is not None:
            self.event_log.append(("command", command))
        if command == self.fail_command:
            raise LabSolutionsTimeoutError(f"simulated timeout for command {command}")
        if command == 1 and self.already_connected:
            raise LabSolutionsCommandError(
                Feedback(
                    command=command,
                    return_code=-3002,
                    error="already connected",
                    fields=MappingProxyType(
                        {
                            "Command": str(command),
                            "Return": "-3002",
                            "Error": "already connected",
                        }
                    ),
                )
            )
        if command == 21 and self.missing_method_once:
            self.missing_method_once = False
            raise LabSolutionsCommandError(
                Feedback(
                    command=command,
                    return_code=-1001,
                    error="No parameter file loaded",
                    fields=MappingProxyType(
                        {
                            "Command": str(command),
                            "Return": "-1001",
                            "Error": "No parameter file loaded",
                        }
                    ),
                )
            )
        if command == self.reject_command:
            raise LabSolutionsCommandError(
                Feedback(
                    command=command,
                    return_code=-3001,
                    error="instrument is not connected",
                    fields=MappingProxyType(
                        {
                            "Command": str(command),
                            "Return": "-3001",
                            "Error": "instrument is not connected",
                        }
                    ),
                )
            )
        if command == 110:
            self.data_file = Path(str(parameters["DataFileName"]))
            self.sample_id = str(parameters["SampleID"])
        if command == 100:
            stem = Path(str(parameters["ParameterFileName"])).stem
            range_text = stem.removeprefix("spectrum_").removesuffix("nm_absorbance")
            lower_text, upper_text, step_text = range_text.split("_")
            lower = float(lower_text.replace("p", "."))
            upper = float(upper_text.replace("p", "."))
            step = float(step_text.replace("p", "."))
            self.wavelengths = [
                lower + index * step
                for index in range(round((upper - lower) / step) + 1)
            ]
        if command == 300:
            self.data_file = Path(str(parameters["DataFileName"]))
            stem = Path(str(parameters["ParameterFileName"])).stem
            wavelength_text = stem.removeprefix("photometric_").removesuffix(
                "nm_absorbance"
            )
            self.wavelengths = [
                float(value.replace("p", ".")) for value in wavelength_text.split("_")
            ]
        if command == 310:
            self.sample_id = str(parameters["SampleID"])
        if command == 400:
            stem = Path(str(parameters["ParameterFileName"])).stem
            tokens = (
                stem.removeprefix("time_course_").removesuffix("_absorbance").split("_")
            )
            self.time_course_interval_seconds = float(
                tokens[1].removesuffix("s").replace("p", ".")
            )
            self.time_course_duration_seconds = float(
                tokens[2].removesuffix("s").replace("p", ".")
            )
        if command == 410:
            self.data_file = Path(str(parameters["DataFileName"]))
            self.sample_id = str(parameters["SampleID"])
        if command == 111:
            assert self.data_file is not None
            assert self.sample_id is not None
            self.data_file.write_bytes(b"SIMULATED VSPD")
            (self.export_dir / f"{self.sample_id}_result.csv").write_text(
                "wavelength,absorbance\n"
                + "".join(
                    f"{wavelength:g},{0.1 + wavelength / 10000:.6f}\n"
                    for wavelength in reversed(self.wavelengths)
                ),
                encoding="utf-8",
            )
        if command == 320:
            assert self.data_file is not None
            assert self.sample_id is not None
            self.data_file.write_bytes(b"SIMULATED VPHD")
            (self.export_dir / f"{self.sample_id}_result.csv").write_text(
                "wavelength_nm,absorbance\n"
                + "".join(
                    f"{wavelength:g},{0.1 + wavelength / 10000:.6f}\n"
                    for wavelength in self.wavelengths
                ),
                encoding="utf-8",
            )
        if command == 411:
            assert self.data_file is not None
            assert self.sample_id is not None
            self.data_file.write_bytes(b"SIMULATED VTMD")
            point_count = (
                round(
                    self.time_course_duration_seconds
                    / self.time_course_interval_seconds
                )
                + 1
            )
            (self.export_dir / f"{self.sample_id}_result.csv").write_text(
                "Time (min),Abs.\n"
                + "".join(
                    f"{index * self.time_course_interval_seconds / 60:g},"
                    f"{0.8 - index * 0.01:.6f}\n"
                    for index in range(point_count)
                ),
                encoding="utf-8",
            )
        return Feedback(
            command=command,
            return_code=0,
            error="",
            fields=MappingProxyType(
                {"Command": str(command), "Return": "0", "Error": ""}
            ),
        )

    def wait_for_export(
        self,
        export_dir: str | Path,
        *,
        pattern: str,
        since: float,
        timeout: float,
        stable_seconds: float,
    ) -> Path:
        if self.fail_export:
            raise LabSolutionsTimeoutError(
                f"Timed out after {timeout}s waiting for a stable export "
                f"matching {pattern!r} in {export_dir}"
            )
        matches = list(Path(export_dir).glob(pattern))
        if len(matches) != 1:
            raise LabSolutionsTimeoutError(
                f"expected one simulated export for {pattern!r}, got {matches}"
            )
        return matches[0]


class FakeRuntimeManager:
    def __init__(
        self,
        command_dir: Path,
        *,
        event_log: list[object] | None = None,
    ) -> None:
        self.command_dir = command_dir
        self.event_log = event_log
        self.calls: list[bool] = []
        self.release_calls = 0
        self.prompt_dismissal_calls: list[float] = []
        self.dismiss_prompt = False
        self.prompt_error: Exception | None = None
        self.ensure_error: Exception | None = None
        self.process_id = 1234

    def ensure_ready(self, *, allow_reconfigure: bool) -> RuntimeReady:
        self.calls.append(allow_reconfigure)
        if self.event_log is not None:
            self.event_log.append(("runtime_ready", allow_reconfigure))
        if self.ensure_error is not None:
            raise self.ensure_error
        return RuntimeReady(
            process_id=self.process_id,
            window_handle=5678,
            launched=False,
            command_directory=self.command_dir,
            command_directory_changed=False,
            waiting_status="Automatic Control - Waiting",
            feedback=Feedback(
                command=0,
                return_code=0,
                error="",
                fields=MappingProxyType({"Command": "0", "Return": "0", "Error": ""}),
            ),
        )

    def release_for_mode_switch(
        self, *, allow_missing_completed_mode: bool = False
    ) -> dict[str, object]:
        self.release_calls += 1
        if self.event_log is not None:
            self.event_log.append(("command", 2))
        return {
            "state": "RELEASED",
            "mode": "spectrum",
            "disconnect": {"command": 2, "return_code": 0},
        }

    def dismiss_parameter_change_baseline_prompt(
        self, *, wait_seconds: float = 0.0
    ) -> bool:
        self.prompt_dismissal_calls.append(wait_seconds)
        if self.prompt_error is not None:
            raise self.prompt_error
        return self.dismiss_prompt


class SpectrumBatchControllerTests(unittest.TestCase):
    def _fixture(self, root: Path) -> tuple[Path, Path]:
        for name in ("control", "export", "data", "templates", "generated"):
            (root / name).mkdir()
        template = root / "templates" / "spectrum_absorbance.vspm"
        template.write_bytes(b"TEMPLATE")
        photometric_template = root / "templates" / "photometric_absorbance.vphm"
        photometric_template.write_bytes(b"PHOTOMETRIC TEMPLATE")
        time_course_template = root / "templates" / "time_course_absorbance.vtmm"
        time_course_template.write_bytes(b"TIME COURSE TEMPLATE")
        generated = root / "generated" / "spectrum_400_700_1nm_absorbance.vspm"
        generated.write_bytes(b"VERIFIED GENERATED METHOD")
        (root / "generated" / "photometric_417nm_absorbance.vphm").write_bytes(
            b"VERIFIED PHOTOMETRIC METHOD"
        )
        (
            root / "generated" / "time_course_400nm_60s_2040s_absorbance.vtmm"
        ).write_bytes(b"VERIFIED TIME COURSE METHOD")
        config = root / "control.toml"
        config.write_text(
            f"""
[labsolutions]
command_dir = "{(root / "control").as_posix()}"
mode = "spectrum"
timeout_seconds = 1.0
poll_interval_seconds = 0.01
lock_timeout_seconds = 1.0

[export]
directory = "{(root / "export").as_posix()}"
pattern = "{{sample_id}}*.csv"
timeout_seconds = 1.0
stable_seconds = 0.0

[spectrum]
data_dir = "{(root / "data").as_posix()}"
measurement_mode = 2
connect_before_run = false
disconnect_after_run = false
discharge_after_measurement = false

[audit]
directory = "{(root / "audit").as_posix()}"

[method_generation]
output_directory = "{(root / "generated").as_posix()}"

[method_templates.spectrum_absorbance]
mode = "spectrum"
signal_type = "absorbance"
method_file = "{template.as_posix()}"

[method_templates.photometric_absorbance]
mode = "photometric"
signal_type = "absorbance"
method_file = "{photometric_template.as_posix()}"

[method_templates.time_course_absorbance]
mode = "time_course"
signal_type = "absorbance"
method_file = "{time_course_template.as_posix()}"

[results]
directory = "{(root / "outputs").as_posix()}"
""".strip(),
            encoding="utf-8",
        )
        return config, generated

    def _plan(
        self,
        config: Path,
        batch_id: str,
        *,
        baseline_policy: str = "new",
        mode: str = "spectrum",
        owned: bool = False,
    ):
        wavelength_arguments = (
            {"wavelengths_nm": [417]}
            if mode == "photometric"
            else {"start_nm": 400, "stop_nm": 700, "step_nm": 1}
        )
        return build_uvvis_sample_batch_plan(
            load_settings(config),
            batch_id=batch_id,
            mode=mode,  # type: ignore[arg-type]
            samples=[
                {"sample_name": "sample A", "sample_id": "sample_a"},
                {"sample_name": "sample B", "sample_id": "sample_b"},
            ],
            reference_name="blank",
            baseline_policy=baseline_policy,  # type: ignore[arg-type]
            **wavelength_arguments,
            **(
                {
                    "student_id": "stu_001",
                    "experiment_name": "experiment A",
                    "session_id": "sess_001",
                }
                if owned
                else {}
            ),
        )

    @staticmethod
    def _owner() -> dict[str, str]:
        return {
            "student_id": "stu_001",
            "experiment_name": "experiment A",
            "session_id": "sess_001",
        }

    def test_batch_owner_rejects_cross_session_access(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: FakeSpectrumClient(root / "export"),  # type: ignore[arg-type]
                runtime_manager_factory=lambda: FakeRuntimeManager(root / "control"),  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "owned_batch", owned=True),
                execution_confirmed=True,
            )

            with self.assertRaisesRegex(
                SpectrumBatchError, "does not belong to the current"
            ):
                controller.get_status(
                    "owned_batch",
                    student_id="stu_001",
                    experiment_name="experiment A",
                    session_id="sess_other",
                )

    def test_remeasure_completed_sample_keeps_baseline_and_next_position(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: FakeRuntimeManager(root / "control"),  # type: ignore[arg-type]
            )
            owner = self._owner()
            controller.start(
                self._plan(config, "remeasure_batch", owned=True),
                execution_confirmed=True,
            )
            baseline = controller.correct_baseline(
                "remeasure_batch", blank_loaded_confirmed=True, **owner
            )["baseline"]
            first = controller.measure_next(
                "remeasure_batch",
                sample_id="001_sample_a",
                sample_loaded_confirmed=True,
                **owner,
            )
            old_result = first["samples"][0]["result"]

            remeasured = controller.remeasure(
                "remeasure_batch",
                sample_id="001_sample_a",
                sample_loaded_confirmed=True,
                **owner,
            )

            self.assertEqual(remeasured["state"], "WAITING_FOR_SAMPLE")
            self.assertEqual(remeasured["next_sample"]["sample_id"], "002_sample_b")
            self.assertEqual(remeasured["baseline"], baseline)
            self.assertEqual(remeasured["completed_sample_count"], 1)
            self.assertEqual(remeasured["remeasurement"]["sample_id"], "001_sample_a")
            self.assertEqual(remeasured["remeasurement"]["attempt_number"], 2)
            self.assertNotEqual(
                remeasured["samples"][0]["result"]["json_file"], ""
            )
            archive = Path(
                controller._read_json(controller._manifest_path("remeasure_batch"))[
                    "samples"
                ][0]["remeasurement_history"][0]["archive_directory"]
            )
            self.assertTrue((archive / "previous-sample-record.json").is_file())
            self.assertTrue(any(archive.rglob("result.json")))
            self.assertTrue(Path(str(old_result["json_file"])).is_file())
            self.assertEqual(
                sum(command == 21 for command, _ in fake.commands),
                1,
                "remeasurement must retain the batch baseline",
            )

    def test_restart_batch_aborts_old_and_waits_for_new_blank(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: FakeRuntimeManager(root / "control"),  # type: ignore[arg-type]
            )
            owner = self._owner()
            controller.start(
                self._plan(config, "restart_old", owned=True),
                execution_confirmed=True,
            )
            controller.correct_baseline(
                "restart_old", blank_loaded_confirmed=True, **owner
            )

            restarted = controller.restart(
                "restart_old",
                self._plan(config, "restart_new", owned=True),
                execution_confirmed=True,
                **owner,
            )

            self.assertEqual(restarted["batch_id"], "restart_new")
            self.assertEqual(restarted["state"], "WAITING_FOR_BLANK")
            self.assertEqual(restarted["completed_sample_count"], 0)
            self.assertEqual(restarted["restarted_from_batch_id"], "restart_old")
            old = controller.get_status("restart_old", **owner)
            self.assertEqual(old["state"], "ABORTED")
            self.assertEqual(old["completed_sample_count"], 0)

    def test_start_clears_orphaned_active_marker_when_manifest_is_gone(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: FakeSpectrumClient(root / "export"),  # type: ignore[arg-type]
                runtime_manager_factory=lambda: FakeRuntimeManager(root / "control"),  # type: ignore[arg-type,return-value]
            )
            controller.active_batch_path.parent.mkdir(parents=True, exist_ok=True)
            controller.active_batch_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "batch_id": "orphaned_batch",
                        "manifest_path": str(root / "data" / "orphaned_batch" / "batch-manifest.json"),
                        "state": "WAITING_FOR_BLANK",
                    }
                ),
                encoding="utf-8",
            )
            controller.runtime_mode_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "batch_id": "orphaned_batch",
                        "mode": "photometric",
                        "batch_state": "WAITING_FOR_BLANK",
                    }
                ),
                encoding="utf-8",
            )

            started = controller.start(
                self._plan(config, "replacement_batch"), execution_confirmed=True
            )

            self.assertEqual(started["batch_id"], "replacement_batch")
            self.assertFalse(controller.active_batch_path.read_text(encoding="utf-8") == "")
            self.assertNotEqual(
                json.loads(controller.active_batch_path.read_text(encoding="utf-8"))["batch_id"],
                "orphaned_batch",
            )

    def test_new_session_supersedes_waiting_batch_for_same_student_experiment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: FakeSpectrumClient(root / "export"),  # type: ignore[arg-type]
                runtime_manager_factory=lambda: FakeRuntimeManager(root / "control"),  # type: ignore[arg-type,return-value]
            )
            old_plan = self._plan(config, "old_session_batch", owned=True)
            controller.start(old_plan, execution_confirmed=True)
            new_plan = self._plan(config, "new_session_batch", owned=True)
            new_plan["session_id"] = "sess_002"
            new_plan["session_directory"] = "sess_002"
            def replace_session_paths(value):
                if isinstance(value, dict):
                    for key, item in list(value.items()):
                        value[key] = replace_session_paths(item)
                elif isinstance(value, list):
                    return [replace_session_paths(item) for item in value]
                elif isinstance(value, str):
                    return value.replace("sess_001", "sess_002")
                return value
            replace_session_paths(new_plan)
            new_plan["status"] = "planned"
            new_plan["execution_readiness"]["ready"] = True
            new_plan["execution_readiness"]["path_conflicts"] = []
            new_plan["execution_readiness"]["blocking_reasons"] = []

            started = controller.start(new_plan, execution_confirmed=True)

            self.assertEqual(started["batch_id"], "new_session_batch")
            self.assertEqual(started["state"], "WAITING_FOR_BLANK")
            old_status = controller.get_status(
                "old_session_batch",
                student_id="stu_001",
                experiment_name="experiment A",
                session_id="sess_001",
            )
            self.assertEqual(old_status["state"], "ABORTED")

    def test_full_two_sample_state_flow_and_archival(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )

            started = controller.start(
                self._plan(config, "batch_001"), execution_confirmed=True
            )
            self.assertEqual(started["state"], "WAITING_FOR_BLANK")
            self.assertEqual([item[0] for item in fake.commands], [100])
            self.assertEqual(runtime.prompt_dismissal_calls, [2.0])

            corrected = controller.correct_baseline(
                "batch_001", blank_loaded_confirmed=True
            )
            self.assertEqual(corrected["state"], "WAITING_FOR_SAMPLE")
            self.assertEqual(corrected["next_sample"]["sample_id"], "001_sample_a")
            self.assertEqual(
                corrected["operator_instruction"]["message_zh"],
                "请放入sample A，放好后告诉我。",
            )
            self.assertEqual(fake.commands[-1][0], 21)
            self.assertEqual(fake.commands[-1][1]["CorrectionType"], 1)

            with self.assertRaisesRegex(SpectrumBatchError, "next sample is"):
                controller.measure_next(
                    "batch_001",
                    sample_id="002_sample_b",
                    sample_loaded_confirmed=True,
                )

            first = controller.measure_next(
                "batch_001",
                sample_id="001_sample_a",
                sample_loaded_confirmed=True,
            )
            self.assertEqual(first["state"], "WAITING_FOR_SAMPLE")
            self.assertEqual(first["completed_sample_count"], 1)
            self.assertEqual(first["next_sample"]["sample_id"], "002_sample_b")
            self.assertTrue(first["operator_instruction"]["requires_confirmation"])
            self.assertEqual(
                first["operator_instruction"]["message_zh"],
                "sample A已测量完成，请取出。请放入sample B，放好后告诉我。",
            )

            completed = controller.measure_next(
                "batch_001",
                sample_id="002_sample_b",
                sample_loaded_confirmed=True,
            )
            self.assertEqual(completed["state"], "COMPLETED")
            self.assertEqual(completed["completed_sample_count"], 2)
            self.assertFalse(completed["operator_instruction"]["requires_confirmation"])
            self.assertEqual(
                completed["operator_instruction"]["message_zh"],
                "sample B已测量完成，本批次全部样品测量结束。",
            )
            self.assertFalse(controller.active_batch_path.exists())
            self.assertEqual(
                [item[0] for item in fake.commands],
                [100, 21, 110, 111, 110, 111],
            )
            self.assertEqual(runtime.calls, [True, False, False, False])
            for sample_id in ("001_sample_a", "002_sample_b"):
                sample_dir = root / "data" / "batch_001" / sample_id
                self.assertTrue((sample_dir / "raw" / f"{sample_id}.vspd").is_file())
                self.assertTrue((sample_dir / "manifest.json").is_file())
                self.assertEqual(len(list((sample_dir / "export").glob("*.csv"))), 2)
                result = json.loads(
                    (sample_dir / "export" / "result.json").read_text(encoding="utf-8")
                )
                self.assertEqual(result["mode"], "spectrum")
                self.assertEqual(result["point_count"], 301)
                self.assertEqual(result["maximum_absorbance"]["wavelength_nm"], 700.0)
                self.assertTrue((sample_dir / "plot" / "result.png").is_file())
                published = root / "outputs" / "batch_001" / sample_id
                self.assertTrue((published / "result.csv").is_file())
                self.assertTrue((published / "result.json").is_file())
                self.assertTrue((published / "result.png").is_file())

            reloaded = SpectrumBatchController(settings)
            self.assertEqual(reloaded.get_status("batch_001")["state"], "COMPLETED")

    def test_confirmations_and_abort_are_state_guarded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            plan = self._plan(config, "batch_abort")

            with self.assertRaisesRegex(SpectrumBatchError, "must be true"):
                controller.start(plan, execution_confirmed=False)
            self.assertFalse((root / "data" / "batch_abort").exists())

            controller.start(plan, execution_confirmed=True)
            with self.assertRaisesRegex(SpectrumBatchError, "must be true"):
                controller.correct_baseline("batch_abort", blank_loaded_confirmed=False)
            with self.assertRaisesRegex(SpectrumBatchError, "must be true"):
                controller.abort(
                    "batch_abort", reason="student stopped", abort_confirmed=False
                )

            aborted = controller.abort(
                "batch_abort", reason="student stopped", abort_confirmed=True
            )
            self.assertEqual(aborted["state"], "ABORTED")
            self.assertFalse(controller.active_batch_path.exists())
            self.assertEqual([item[0] for item in fake.commands], [100])

    def test_abort_waiting_sample_preserves_completed_results_and_releases_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: FakeRuntimeManager(root / "control"),  # type: ignore[arg-type]
            )
            owner = self._owner()
            controller.start(
                self._plan(config, "batch_release", owned=True),
                execution_confirmed=True,
            )
            controller.correct_baseline(
                "batch_release", blank_loaded_confirmed=True, **owner
            )
            measured = controller.measure_next(
                "batch_release",
                sample_id="001_sample_a",
                sample_loaded_confirmed=True,
                **owner,
            )
            first_result = measured["samples"][0]["result"]

            aborted = controller.abort(
                "batch_release",
                reason="student released instrument from pad",
                abort_confirmed=True,
                **owner,
            )

            self.assertEqual(aborted["state"], "ABORTED")
            self.assertEqual(aborted["completed_sample_count"], 1)
            self.assertEqual(aborted["samples"][0]["result"], first_result)
            self.assertFalse(controller.active_batch_path.exists())
            runtime_state = json.loads(
                controller.runtime_mode_path.read_text(encoding="utf-8")
            )
            self.assertEqual(runtime_state["batch_id"], "batch_release")
            self.assertEqual(runtime_state["batch_state"], "ABORTED")

    def test_nested_student_batch_can_be_reloaded_after_active_marker_is_cleared(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            batch_id = "uvvis_20260724_153012"
            plan = build_uvvis_sample_batch_plan(
                settings,
                batch_id=batch_id,
                mode="spectrum",
                samples=[{"sample_name": "1号样品", "sample_id": "sample_01"}],
                reference_name="blank",
                start_nm=400,
                stop_nm=700,
                step_nm=1,
                student_id="stu_20240001",
                experiment_name="银纳米粒子的制备与表征",
                session_id="session_001",
            )

            started = controller.start(plan, execution_confirmed=True)
            expected_directory = (
                root
                / "data"
                / student_storage_key("stu_20240001")
                / "银纳米粒子的制备与表征"
                / "session_001"
                / "uvvis"
                / ".batches"
                / batch_id
            )
            self.assertEqual(Path(started["batch_directory"]), expected_directory)
            self.assertTrue((expected_directory / "batch-manifest.json").is_file())
            result_directory = (
                root
                / "data"
                / student_storage_key("stu_20240001")
                / "银纳米粒子的制备与表征"
                / "session_001"
                / "uvvis"
                / "1号样品"
                / f"spectrum_{batch_id}"
            )
            self.assertTrue((result_directory / "raw").is_dir())

            controller.abort(
                batch_id,
                reason="test completed",
                abort_confirmed=True,
            )
            self.assertFalse(controller.active_batch_path.exists())

            reloaded = SpectrumBatchController(settings)
            status = reloaded.get_status(batch_id)
            self.assertEqual(status["state"], "ABORTED")
            self.assertEqual(status["student_account"], "20240001")
            self.assertEqual(status["experiment_name"], "银纳米粒子的制备与表征")
            self.assertEqual(status["session_id"], "session_001")
            self.assertEqual(Path(status["batch_directory"]), expected_directory)

    def test_time_course_batch_executes_400_410_411_and_returns_record_rows(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            plan = build_uvvis_sample_batch_plan(
                settings,
                batch_id="kinetics_400nm",
                mode="time_course",
                samples=[{"sample_name": "2号 Ag NPs", "sample_id": "sample_2"}],
                reference_name="sample_2_reference",
                wavelength_nm=400,
                interval_seconds=60,
                duration_seconds=2040,
                student_id="stu_20240001",
                experiment_name="Ag纳米粒子的制备及应用",
                session_id="session_kinetics",
            )

            started = controller.start(plan, execution_confirmed=True)
            self.assertEqual(started["state"], "WAITING_FOR_BLANK")
            controller.correct_baseline("kinetics_400nm", blank_loaded_confirmed=True)
            completed = controller.measure_next(
                "kinetics_400nm",
                sample_id="001_sample_2",
                sample_loaded_confirmed=True,
            )

            self.assertEqual(completed["state"], "COMPLETED")
            self.assertEqual(
                [command for command, _ in fake.commands],
                [1, 400, 21, 410, 411],
            )
            command_411 = fake.commands[-1][1]
            self.assertGreaterEqual(float(command_411["timeout"]), 2160.0)
            result = completed["samples"][0]["result"]
            self.assertEqual(result["mode"], "time_course")
            self.assertEqual(result["point_count"], 35)
            self.assertEqual(result["record_rows"][0]["time_min"], 0.0)
            self.assertEqual(result["record_rows"][-1]["time_min"], 34.0)
            sample_dir = (
                root
                / "data"
                / student_storage_key("stu_20240001")
                / "Ag纳米粒子的制备及应用"
                / "session_kinetics"
                / "uvvis"
                / "2号 Ag NPs"
                / "time_course_kinetics_400nm"
            )
            self.assertTrue((sample_dir / "raw" / "2号 Ag NPs.vtmd").is_file())
            self.assertTrue((sample_dir / "2号 Ag NPs.csv").is_file())
            self.assertTrue((sample_dir / "2号 Ag NPs.json").is_file())
            self.assertTrue((sample_dir / "2号 Ag NPs.png").is_file())
            self.assertFalse((sample_dir / "export").exists())
            self.assertFalse((sample_dir / "plot").exists())
            self.assertEqual(list((root / "export").glob("*.csv")), [])

    def test_start_accepts_command_1_already_connected_feedback(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            config.write_text(
                config.read_text(encoding="utf-8").replace(
                    "connect_before_run = false",
                    "connect_before_run = true",
                ),
                encoding="utf-8",
            )
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            fake.already_connected = True
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )

            started = controller.start(
                self._plan(config, "batch_connected"), execution_confirmed=True
            )

            self.assertEqual(started["state"], "WAITING_FOR_BLANK")
            self.assertEqual([item[0] for item in fake.commands], [1, 100])
            manifest = json.loads(
                (root / "data" / "batch_connected" / "batch-manifest.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(manifest["commands"][1]["return_code"], -3002)
            self.assertEqual(
                manifest["commands"][1]["phase"], "start:already_connected"
            )
            self.assertEqual(
                manifest["events"][-2]["type"], "instrument_already_connected"
            )

    def test_prompt_dismissal_failure_requires_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            runtime.prompt_error = RuntimeError("cannot close prompt")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )

            with self.assertRaisesRegex(RuntimeError, "cannot close prompt"):
                controller.start(
                    self._plan(config, "batch_prompt_failure"),
                    execution_confirmed=True,
                )

            status = controller.get_status("batch_prompt_failure")
            self.assertEqual(status["state"], "RECOVERY_REQUIRED")
            self.assertEqual(status["last_error"]["operation"], "start")

    def test_timeout_enters_recovery_and_blocks_abort(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "batch_recovery"), execution_confirmed=True
            )
            fake.fail_command = 21

            with self.assertRaises(LabSolutionsTimeoutError):
                controller.correct_baseline(
                    "batch_recovery", blank_loaded_confirmed=True
                )

            status = controller.get_status("batch_recovery")
            self.assertEqual(status["state"], "RECOVERY_REQUIRED")
            self.assertEqual(status["last_error"]["operation"], "correct_baseline")
            with self.assertRaisesRegex(SpectrumBatchError, "can only be aborted"):
                controller.abort(
                    "batch_recovery",
                    reason="cannot continue",
                    abort_confirmed=True,
                )

    def test_baseline_reloads_spectrum_method_once_after_minus_1001(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            runtime.dismiss_prompt = True
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "batch_reload_missing_method"),
                execution_confirmed=True,
            )
            fake.missing_method_once = True

            corrected = controller.correct_baseline(
                "batch_reload_missing_method", blank_loaded_confirmed=True
            )

            self.assertEqual(corrected["state"], "WAITING_FOR_SAMPLE")
            self.assertEqual(
                [command for command, _parameters in fake.commands],
                [100, 21, 100, 21],
            )
            manifest = controller._read_json(
                controller._manifest_path("batch_reload_missing_method")
            )
            self.assertIn(
                "baseline_method_reloaded",
                {event["type"] for event in manifest["events"]},
            )

    def test_runtime_restart_invalidates_baseline_without_scanning_sample(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "batch_runtime_restart"),
                execution_confirmed=True,
            )
            controller.correct_baseline(
                "batch_runtime_restart", blank_loaded_confirmed=True
            )
            runtime.process_id = 4321

            result = controller.measure_next(
                "batch_runtime_restart",
                sample_id="001_sample_a",
                sample_loaded_confirmed=True,
            )

            self.assertEqual(result["state"], "WAITING_FOR_BLANK")
            self.assertEqual(result["baseline"]["status"], "PENDING")
            self.assertEqual(result["samples"][0]["status"], "PENDING")
            self.assertNotIn(110, [command for command, _ in fake.commands])
            self.assertNotIn(111, [command for command, _ in fake.commands])
            manifest = controller._read_json(
                controller._manifest_path("batch_runtime_restart")
            )
            self.assertEqual(
                manifest["baseline"]["invalidated_reason"],
                "runtime_process_changed",
            )
            self.assertEqual(
                manifest["events"][-1]["type"],
                "baseline_invalidated_runtime_restart",
            )

    def test_invalid_spectrum_export_requires_result_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "batch_bad_spectrum"), execution_confirmed=True
            )
            controller.correct_baseline(
                "batch_bad_spectrum", blank_loaded_confirmed=True
            )
            fake.wavelengths = [400.0, 700.0]

            with self.assertRaises(SpectrumResultError):
                controller.measure_next(
                    "batch_bad_spectrum",
                    sample_id="001_sample_a",
                    sample_loaded_confirmed=True,
                )

            status = controller.get_status("batch_bad_spectrum")
            self.assertEqual(status["state"], "RECOVERY_REQUIRED")
            self.assertEqual(
                status["last_error"]["operation"],
                "process_result:001_sample_a",
            )

    def test_export_timeout_recovers_from_saved_vspd_without_remeasurement(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            fake.fail_export = True
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "batch_vspd_recovery"),
                execution_confirmed=True,
            )
            controller.correct_baseline(
                "batch_vspd_recovery", blank_loaded_confirmed=True
            )
            with self.assertRaises(LabSolutionsTimeoutError):
                controller.measure_next(
                    "batch_vspd_recovery",
                    sample_id="001_sample_a",
                    sample_loaded_confirmed=True,
                )
            commands_before_recovery = list(fake.commands)

            def normalize_saved_vspd(**kwargs: object) -> list[object]:
                csv_file = Path(str(kwargs["csv_file"]))
                csv_file.write_text(
                    "wavelength_nm,absorbance\n"
                    + "".join(
                        f"{wavelength},{0.1 + wavelength / 10000:.6f}\n"
                        for wavelength in range(400, 701)
                    ),
                    encoding="utf-8",
                )
                return []

            with patch(
                "shimadzu_uvvis.batch_workflow.normalize_spectrum_data_file",
                side_effect=normalize_saved_vspd,
            ):
                recovered = controller.recover_spectrum_result("batch_vspd_recovery")

            self.assertEqual(recovered["state"], "WAITING_FOR_SAMPLE")
            self.assertEqual(recovered["completed_sample_count"], 1)
            self.assertEqual(fake.commands, commands_before_recovery)
            sample_dir = root / "data" / "batch_vspd_recovery" / "001_sample_a"
            self.assertTrue((sample_dir / "export" / "result.csv").is_file())
            self.assertTrue((sample_dir / "export" / "result.json").is_file())
            self.assertTrue((sample_dir / "plot" / "result.png").is_file())

    def test_photometric_manifest_failure_before_311_recovers_without_measurement(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "batch_photometric_recovery", mode="photometric"),
                execution_confirmed=True,
            )
            controller.correct_baseline(
                "batch_photometric_recovery", blank_loaded_confirmed=True
            )

            from shimadzu_uvvis import batch_workflow

            real_write_json_atomic = batch_workflow.write_json_atomic
            failure_injected = False

            def fail_manifest_once(path: Path, payload: object) -> Path:
                nonlocal failure_injected
                commands = payload.get("commands", []) if isinstance(payload, dict) else []
                if (
                    not failure_injected
                    and Path(path).name == "batch-manifest.json"
                    and commands
                    and commands[-1].get("command") == 310
                ):
                    failure_injected = True
                    error = PermissionError(
                        f"[WinError 5] access denied: temporary -> {path}"
                    )
                    error.winerror = 5  # type: ignore[attr-defined]
                    raise error
                return real_write_json_atomic(path, payload)  # type: ignore[arg-type]

            with patch(
                "shimadzu_uvvis.batch_workflow.write_json_atomic",
                side_effect=fail_manifest_once,
            ):
                recovered = controller.measure_next(
                    "batch_photometric_recovery",
                    sample_id="001_sample_a",
                    sample_loaded_confirmed=True,
                )

            self.assertTrue(failure_injected)
            self.assertEqual(recovered["state"], "WAITING_FOR_SAMPLE")
            self.assertEqual(recovered["next_sample"]["sample_id"], "001_sample_a")
            self.assertIsNone(recovered["last_error"])
            self.assertTrue(recovered["last_recovery"]["automatic"])
            self.assertEqual([command for command, _ in fake.commands][-2:], [300, 310])
            manifest = json.loads(
                (
                    root
                    / "data"
                    / "batch_photometric_recovery"
                    / "batch-manifest.json"
                ).read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["samples"][0]["status"], "PENDING")
            self.assertNotIn("started_at_utc", manifest["samples"][0])
            self.assertEqual(
                manifest["events"][-1]["type"],
                "photometric_pre_acquisition_auto_recovered",
            )
            self.assertEqual(len(manifest["recovery_history"]), 1)

    def test_photometric_pre_acquisition_recovery_refuses_command_311_history(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "batch_unsafe_recovery", mode="photometric"),
                execution_confirmed=True,
            )
            controller.correct_baseline(
                "batch_unsafe_recovery", blank_loaded_confirmed=True
            )
            manifest_path = root / "data" / "batch_unsafe_recovery" / "batch-manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            sample = manifest["samples"][0]
            sample["status"] = "RECOVERY_REQUIRED"
            sample["started_at_utc"] = "2026-08-18T10:00:00.000+00:00"
            manifest["state"] = "RECOVERY_REQUIRED"
            phase = "sample:001_sample_a:segment:1"
            manifest["commands"].extend(
                [
                    {"command": 310, "return_code": 0, "phase": phase},
                    {"command": 311, "return_code": 0, "phase": phase},
                ]
            )
            manifest["last_error"] = {
                "operation": "measure:001_sample_a",
                "type": "PermissionError",
                "message": "[WinError 5] batch-manifest.json",
            }
            from shimadzu_uvvis.audit import write_json_atomic

            write_json_atomic(manifest_path, manifest)
            controller._set_active(manifest)

            with self.assertRaisesRegex(
                SpectrumBatchError, "before acquisition Command 311"
            ):
                controller.recover_photometric_pre_acquisition(
                    "batch_unsafe_recovery"
                )

    def test_definite_command_rejection_ends_batch_without_recovery_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "batch_rejected"), execution_confirmed=True
            )
            fake.reject_command = 21

            with self.assertRaises(LabSolutionsCommandError):
                controller.correct_baseline(
                    "batch_rejected", blank_loaded_confirmed=True
                )

            status = controller.get_status("batch_rejected")
            self.assertEqual(status["state"], "FAILED")
            self.assertFalse(controller.active_batch_path.exists())

    def test_valid_baseline_is_reused_without_command_21(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "batch_first"), execution_confirmed=True
            )
            controller.correct_baseline("batch_first", blank_loaded_confirmed=True)
            controller.abort(
                "batch_first", reason="baseline validation only", abort_confirmed=True
            )

            before = len(fake.commands)
            reused = controller.start(
                self._plan(
                    config,
                    "batch_reuse",
                    baseline_policy="reuse_valid",
                ),
                execution_confirmed=True,
            )
            self.assertEqual(reused["state"], "WAITING_FOR_SAMPLE")
            self.assertEqual(reused["baseline"]["status"], "REUSED")
            self.assertEqual(
                [item[0] for item in fake.commands[before:]],
                [100],
            )

    def test_connected_session_reuses_baseline_with_connect_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "batch_first"), execution_confirmed=True
            )
            controller.correct_baseline("batch_first", blank_loaded_confirmed=True)
            controller.abort(
                "batch_first", reason="baseline validation only", abort_confirmed=True
            )

            config.write_text(
                config.read_text(encoding="utf-8").replace(
                    "connect_before_run = false",
                    "connect_before_run = true",
                ),
                encoding="utf-8",
            )
            connected_settings = load_settings(config)
            fake.already_connected = True
            connected_controller = SpectrumBatchController(
                connected_settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )

            before = len(fake.commands)
            reused = connected_controller.start(
                self._plan(
                    config,
                    "batch_reuse_connected",
                    baseline_policy="reuse_valid",
                ),
                execution_confirmed=True,
            )

            self.assertEqual(reused["state"], "WAITING_FOR_SAMPLE")
            self.assertEqual(reused["baseline"]["status"], "REUSED")
            self.assertEqual(
                [item[0] for item in fake.commands[before:]],
                [1, 100],
            )

    def test_new_connection_rejects_reuse_and_waits_for_blank(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "batch_first"), execution_confirmed=True
            )
            controller.correct_baseline("batch_first", blank_loaded_confirmed=True)
            controller.abort(
                "batch_first", reason="baseline validation only", abort_confirmed=True
            )

            config.write_text(
                config.read_text(encoding="utf-8").replace(
                    "connect_before_run = false",
                    "connect_before_run = true",
                ),
                encoding="utf-8",
            )
            connected_settings = load_settings(config)
            connected_controller = SpectrumBatchController(
                connected_settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )

            before = len(fake.commands)
            started = connected_controller.start(
                self._plan(
                    config,
                    "batch_reuse_new_connection",
                    baseline_policy="reuse_valid",
                ),
                execution_confirmed=True,
            )

            self.assertEqual(started["state"], "WAITING_FOR_BLANK")
            self.assertEqual(started["baseline"]["policy"], "new")
            self.assertEqual(started["baseline"]["status"], "PENDING")
            self.assertEqual(
                started["baseline"]["reuse_rejected_reason"],
                "instrument_connection_reestablished",
            )
            self.assertEqual(
                [item[0] for item in fake.commands[before:]],
                [1, 100],
            )
            manifest = json.loads(
                (
                    root / "data" / "batch_reuse_new_connection" / "batch-manifest.json"
                ).read_text(encoding="utf-8")
            )
            self.assertIn(
                "baseline_reuse_rejected_new_connection",
                [event["type"] for event in manifest["events"]],
            )

    def test_completed_spectrum_batch_switches_to_photometric_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            events: list[object] = []
            fake = FakeSpectrumClient(root / "export", event_log=events)
            runtime = FakeRuntimeManager(root / "control", event_log=events)
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "completed_spectrum"), execution_confirmed=True
            )
            controller.correct_baseline(
                "completed_spectrum", blank_loaded_confirmed=True
            )
            controller.measure_next(
                "completed_spectrum",
                sample_id="001_sample_a",
                sample_loaded_confirmed=True,
            )
            completed = controller.measure_next(
                "completed_spectrum",
                sample_id="002_sample_b",
                sample_loaded_confirmed=True,
            )
            self.assertEqual(completed["state"], "COMPLETED")

            event_count_before_switch = len(events)
            started = controller.start(
                self._plan(
                    config,
                    "photometric_after_completed",
                    mode="photometric",
                    baseline_policy="reuse_valid",
                ),
                execution_confirmed=True,
            )

            switch_events = events[event_count_before_switch:]
            self.assertNotIn(("command", 1), switch_events)
            self.assertLess(
                switch_events.index(("command", 2)),
                switch_events.index(("runtime_ready", True)),
            )
            self.assertLess(
                switch_events.index(("runtime_ready", True)),
                switch_events.index(("command", 300)),
            )
            self.assertEqual(runtime.release_calls, 1)
            self.assertEqual(started["state"], "WAITING_FOR_SAMPLE")
            self.assertEqual(started["baseline"]["status"], "REUSED")
            manifest = json.loads(
                (
                    root
                    / "data"
                    / "photometric_after_completed"
                    / "batch-manifest.json"
                ).read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["mode_transition"]["from_mode"], "spectrum")
            self.assertEqual(manifest["mode_transition"]["to_mode"], "photometric")
            self.assertEqual(
                manifest["mode_transition"]["source_batch_state"], "COMPLETED"
            )
            self.assertEqual(
                manifest["baseline"]["record"]["carried_forward_from"]["mode"],
                "spectrum",
            )
            self.assertTrue(
                any(
                    event.get("type") == "baseline_carried_forward"
                    for event in manifest["events"]
                )
            )

    def test_completed_spectrum_batch_switches_to_time_course_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            events: list[object] = []
            fake = FakeSpectrumClient(root / "export", event_log=events)
            runtime = FakeRuntimeManager(root / "control", event_log=events)
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "spectrum_before_kinetics"),
                execution_confirmed=True,
            )
            controller.correct_baseline(
                "spectrum_before_kinetics", blank_loaded_confirmed=True
            )
            controller.measure_next(
                "spectrum_before_kinetics",
                sample_id="001_sample_a",
                sample_loaded_confirmed=True,
            )
            controller.measure_next(
                "spectrum_before_kinetics",
                sample_id="002_sample_b",
                sample_loaded_confirmed=True,
            )

            plan = build_uvvis_sample_batch_plan(
                settings,
                batch_id="kinetics_after_spectrum",
                mode="time_course",
                samples=[
                    {"sample_name": "2号Ag NPs反应液", "sample_id": "ag_np_2_reaction"},
                    {"sample_name": "4号Ag NPs反应液", "sample_id": "ag_np_4_reaction"},
                ],
                reference_name="kinetics_blank",
                baseline_policy="new",
                wavelength_nm=400,
                interval_seconds=60,
                duration_seconds=2040,
            )
            event_count_before_switch = len(events)
            started = controller.start(plan, execution_confirmed=True)

            switch_events = events[event_count_before_switch:]
            self.assertLess(switch_events.index(("command", 1)), switch_events.index(("command", 400)))
            self.assertLess(
                switch_events.index(("command", 2)),
                switch_events.index(("runtime_ready", True)),
            )
            self.assertLess(
                switch_events.index(("runtime_ready", True)),
                switch_events.index(("command", 400)),
            )
            self.assertEqual(runtime.release_calls, 1)
            self.assertEqual(started["state"], "WAITING_FOR_BLANK")
            manifest = json.loads(
                (
                    root
                    / "data"
                    / "kinetics_after_spectrum"
                    / "batch-manifest.json"
                ).read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["mode_transition"]["from_mode"], "spectrum")
            self.assertEqual(manifest["mode_transition"]["to_mode"], "time_course")
            self.assertEqual(
                manifest["mode_transition"]["source_batch_state"], "COMPLETED"
            )

    def test_aborted_batch_allows_switch_and_forces_new_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "aborted_spectrum"), execution_confirmed=True
            )
            controller.abort(
                "aborted_spectrum",
                reason="switch mode",
                abort_confirmed=True,
            )

            started = controller.start(
                self._plan(
                    config,
                    "photometric_after_abort",
                    mode="photometric",
                    baseline_policy="reuse_valid",
                ),
                execution_confirmed=True,
            )

            self.assertEqual(runtime.release_calls, 1)
            self.assertEqual(started["state"], "WAITING_FOR_BLANK")
            self.assertEqual(started["baseline"]["policy"], "new")
            self.assertEqual(
                started["baseline"]["reuse_rejected_reason"],
                "baseline_context_changed",
            )

    def test_terminal_runtime_record_allows_switch_when_old_manifest_was_archived(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "completed_then_archived"),
                execution_confirmed=True,
            )
            controller.correct_baseline(
                "completed_then_archived", blank_loaded_confirmed=True
            )
            controller.measure_next(
                "completed_then_archived",
                sample_id="001_sample_a",
                sample_loaded_confirmed=True,
            )
            controller.measure_next(
                "completed_then_archived",
                sample_id="002_sample_b",
                sample_loaded_confirmed=True,
            )
            (root / "data" / "completed_then_archived" / "batch-manifest.json").unlink()

            started = controller.start(
                self._plan(
                    config,
                    "photometric_after_archive",
                    mode="photometric",
                ),
                execution_confirmed=True,
            )

            self.assertEqual(started["state"], "WAITING_FOR_BLANK")
            self.assertEqual(runtime.release_calls, 1)
            self.assertTrue(started["mode_transition"]["source_manifest_missing"])

    def test_failed_or_recovery_batch_cannot_be_mode_switch_source(self) -> None:
        for failure_kind, expected_state in (
            ("reject", "FAILED"),
            ("timeout", "RECOVERY_REQUIRED"),
        ):
            with self.subTest(failure_kind=failure_kind):
                with tempfile.TemporaryDirectory() as temporary_directory:
                    root = Path(temporary_directory)
                    config, _ = self._fixture(root)
                    settings = load_settings(config)
                    fake = FakeSpectrumClient(root / "export")
                    runtime = FakeRuntimeManager(root / "control")
                    controller = SpectrumBatchController(
                        settings,
                        client_factory=lambda: fake,  # type: ignore[arg-type]
                        runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
                    )
                    if failure_kind == "reject":
                        fake.reject_command = 100
                        expected_error = LabSolutionsCommandError
                    else:
                        fake.fail_command = 100
                        expected_error = LabSolutionsTimeoutError
                    with self.assertRaises(expected_error):
                        controller.start(
                            self._plan(config, f"{failure_kind}_spectrum"),
                            execution_confirmed=True,
                        )
                    fake.reject_command = None
                    fake.fail_command = None
                    controller.active_batch_path.unlink(missing_ok=True)

                    with self.assertRaisesRegex(
                        SpectrumBatchError,
                        f"current state is '{expected_state}'",
                    ):
                        controller.start(
                            self._plan(
                                config,
                                f"photometric_after_{failure_kind}",
                                mode="photometric",
                            ),
                            execution_confirmed=True,
                        )

                    self.assertEqual(runtime.release_calls, 0)

    def test_completed_same_mode_batch_reuses_baseline_without_releasing_runtime(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "same_mode_first"), execution_confirmed=True
            )
            controller.correct_baseline(
                "same_mode_first", blank_loaded_confirmed=True
            )
            controller.measure_next(
                "same_mode_first",
                sample_id="001_sample_a",
                sample_loaded_confirmed=True,
            )
            completed = controller.measure_next(
                "same_mode_first",
                sample_id="002_sample_b",
                sample_loaded_confirmed=True,
            )
            self.assertEqual(completed["state"], "COMPLETED")

            started = controller.start(
                self._plan(
                    config,
                    "same_mode_second",
                    baseline_policy="reuse_valid",
                ),
                execution_confirmed=True,
            )

            self.assertEqual(runtime.release_calls, 0)
            self.assertEqual(started["state"], "WAITING_FOR_SAMPLE")
            self.assertEqual(started["baseline"]["status"], "REUSED")

    def test_method_change_rejects_baseline_reuse_and_requires_new_baseline(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, generated = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "method_before_change"), execution_confirmed=True
            )
            controller.correct_baseline(
                "method_before_change", blank_loaded_confirmed=True
            )
            controller.abort(
                "method_before_change",
                reason="method updated",
                abort_confirmed=True,
            )
            generated.write_bytes(b"CHANGED VERIFIED METHOD")

            started = controller.start(
                self._plan(
                    config,
                    "method_after_change",
                    baseline_policy="reuse_valid",
                ),
                execution_confirmed=True,
            )

            self.assertEqual(started["state"], "WAITING_FOR_BLANK")
            self.assertEqual(started["baseline"]["policy"], "new")
            self.assertEqual(
                started["baseline"]["reuse_rejected_reason"],
                "baseline_context_changed",
            )
            self.assertEqual(runtime.release_calls, 0)

    def test_target_start_retry_rechecks_that_previous_mode_stayed_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config, _ = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            controller.start(
                self._plan(config, "retry_source"), execution_confirmed=True
            )
            controller.abort(
                "retry_source", reason="switch mode", abort_confirmed=True
            )
            runtime.ensure_error = RuntimeError("target runtime failed")
            target_plan = self._plan(
                config,
                "retry_photometric",
                mode="photometric",
            )

            with self.assertRaisesRegex(RuntimeError, "target runtime failed"):
                controller.start(target_plan, execution_confirmed=True)
            runtime_record = json.loads(
                controller.runtime_mode_path.read_text(encoding="utf-8")
            )
            self.assertEqual(runtime_record["automatic_control_state"], "RELEASED")
            self.assertEqual(runtime.release_calls, 1)

            runtime.ensure_error = None
            controller.start(target_plan, execution_confirmed=True)

            self.assertEqual(runtime.release_calls, 2)
            manifest = json.loads(
                (
                    root / "data" / "retry_photometric" / "batch-manifest.json"
                ).read_text(encoding="utf-8")
            )
            self.assertTrue(manifest["mode_transition"]["release_reused"])
            self.assertEqual(
                manifest["mode_transition"]["release_recheck"]["state"],
                "RELEASED",
            )


class PhotometricBatchControllerTests(unittest.TestCase):
    def _fixture(self, root: Path) -> Path:
        for name in ("control", "export", "data", "templates", "generated"):
            (root / name).mkdir()
        template = root / "templates" / "photometric_absorbance.vphm"
        template.write_bytes(b"TEMPLATE")
        groups = [
            list(range(400, 500, 10)),
            list(range(500, 600, 10)),
            list(range(600, 700, 10)),
            [700],
        ]
        for group in groups:
            joined = "_".join(str(value) for value in group)
            (
                root / "generated" / f"photometric_{joined}nm_absorbance.vphm"
            ).write_bytes(b"VERIFIED PHOTOMETRIC METHOD")
        config = root / "control.toml"
        config.write_text(
            f"""
[labsolutions]
command_dir = "{(root / "control").as_posix()}"
mode = "spectrum"
timeout_seconds = 1.0
poll_interval_seconds = 0.01
lock_timeout_seconds = 1.0

[export]
directory = "{(root / "export").as_posix()}"
pattern = "{{sample_id}}*.csv"
timeout_seconds = 1.0
stable_seconds = 0.0

[spectrum]
data_dir = "{(root / "data").as_posix()}"
measurement_mode = 2
connect_before_run = false
disconnect_after_run = false
discharge_after_measurement = false

[method_generation]
output_directory = "{(root / "generated").as_posix()}"

[method_templates.photometric_absorbance]
mode = "photometric"
signal_type = "absorbance"
method_file = "{template.as_posix()}"

[results]
directory = "{(root / "outputs").as_posix()}"
""".strip(),
            encoding="utf-8",
        )
        return config

    def test_one_confirmation_runs_all_four_photometric_segments(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            plan = build_uvvis_sample_batch_plan(
                settings,
                batch_id="photo_batch",
                samples=[{"sample_name": "sample A", "sample_id": "sample_a"}],
                reference_name="blank",
                start_nm=400,
                stop_nm=700,
                step_nm=10,
            )

            started = controller.start(plan, execution_confirmed=True)
            self.assertEqual(started["state"], "WAITING_FOR_BLANK")
            self.assertEqual([command for command, _ in fake.commands], [300])

            corrected = controller.correct_baseline(
                "photo_batch", blank_loaded_confirmed=True
            )
            self.assertEqual(corrected["state"], "WAITING_FOR_SAMPLE")
            self.assertEqual([command for command, _ in fake.commands], [300, 21, 321])

            completed = controller.measure_next(
                "photo_batch",
                sample_id="001_sample_a",
                sample_loaded_confirmed=True,
            )
            self.assertEqual(completed["state"], "COMPLETED")
            self.assertEqual(
                [command for command, _ in fake.commands],
                [300, 21, 321] + [300, 310, 311, 320, 321] * 4,
            )
            sample_dir = root / "data" / "photo_batch" / "001_sample_a"
            self.assertEqual(len(list((sample_dir / "raw").glob("*.vphd"))), 4)
            self.assertEqual(len(list((sample_dir / "export").glob("*.csv"))), 5)
            result = sample_dir / "export" / "result.csv"
            self.assertEqual(len(result.read_text(encoding="utf-8").splitlines()), 32)
            self.assertTrue((sample_dir / "plot" / "result.png").is_file())
            published = root / "outputs" / "photo_batch" / "001_sample_a"
            self.assertTrue((published / "result.csv").is_file())
            self.assertTrue((published / "result.json").is_file())
            self.assertTrue((published / "result.png").is_file())


    def test_photometric_baseline_reloads_missing_method_without_measuring(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            settings = load_settings(self._fixture(root))
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(settings,
                client_factory=lambda: fake, runtime_manager_factory=lambda: runtime)
            plan = build_uvvis_sample_batch_plan(settings, batch_id="photo_reload",
                samples=[{"sample_name": "sample A", "sample_id": "sample_a"}],
                reference_name="blank", start_nm=400, stop_nm=700, step_nm=10)
            controller.start(plan, execution_confirmed=True)
            fake.missing_method_once = True
            result = controller.correct_baseline("photo_reload", blank_loaded_confirmed=True)
            self.assertEqual(result["state"], "WAITING_FOR_SAMPLE")
            self.assertEqual([c for c, _ in fake.commands], [300, 21, 300, 21, 321])
            self.assertNotEqual(fake.commands[0][1]["DataFileName"], fake.commands[2][1]["DataFileName"])

    def test_completed_photometric_segment_is_not_measured_again(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config = self._fixture(root)
            settings = load_settings(config)
            fake = FakeSpectrumClient(root / "export")
            runtime = FakeRuntimeManager(root / "control")
            controller = SpectrumBatchController(
                settings,
                client_factory=lambda: fake,  # type: ignore[arg-type]
                runtime_manager_factory=lambda: runtime,  # type: ignore[arg-type]
            )
            plan = build_uvvis_sample_batch_plan(
                settings,
                batch_id="photo_resume",
                samples=[{"sample_name": "sample A", "sample_id": "sample_a"}],
                reference_name="blank",
                start_nm=400,
                stop_nm=700,
                step_nm=10,
            )
            controller.start(plan, execution_confirmed=True)
            controller.correct_baseline("photo_resume", blank_loaded_confirmed=True)

            manifest_path = root / "data" / "photo_resume" / "batch-manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            sample = manifest["samples"][0]
            first_segment = sample["segments"][0]
            raw_path = Path(first_segment["raw_data_file"])
            raw_path.write_bytes(b"ALREADY COMPLETED")
            normalized = Path(sample["paths"]["export_directory"]) / "segment_01.csv"
            normalized.write_text(
                "wavelength_nm,absorbance\n"
                + "".join(
                    f"{wavelength:g},0.1\n"
                    for wavelength in first_segment["wavelengths_nm"]
                ),
                encoding="utf-8",
            )
            sample["completed_segments"] = [
                {
                    "segment_index": 1,
                    "sample_id": first_segment["sample_id"],
                    "wavelengths_nm": first_segment["wavelengths_nm"],
                    "method_file": first_segment["method_file"],
                    "raw_data": {"path": str(raw_path)},
                    "export": {"path": str(normalized)},
                    "export_source": str(raw_path),
                    "result_source_kind": "labsolutions_vphd",
                }
            ]
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            before = len(fake.commands)

            completed = controller.measure_next(
                "photo_resume",
                sample_id="001_sample_a",
                sample_loaded_confirmed=True,
            )

            self.assertEqual(completed["state"], "COMPLETED")
            self.assertEqual(
                [command for command, _ in fake.commands[before:]],
                [300, 310, 311, 320, 321] * 3,
            )
            result = root / "data" / "photo_resume" / "001_sample_a" / "export"
            self.assertEqual(len((result / "result.csv").read_text().splitlines()), 32)


if __name__ == "__main__":
    unittest.main()
