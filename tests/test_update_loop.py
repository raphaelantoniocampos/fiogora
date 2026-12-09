"""Once the robot has applied an employee update, the next sync must not create it again.

It did, on every sync: a cached Ahgora export from before the tasks ran hid what they had
done; the robot reported departments and locations missing in Ahgora as changed (and
unchecked every location when the mapped one did not exist); and the sync compared
locations differently from how the robot checked them. The tests here run the sync, the
robot and the sync again, instead of checking each one with the others mocked."""

import os
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pandas as pd
import pytest

from app.core.settings import settings
from app.domain.enums import AutomationTaskType
from app.infrastructure.automation.web.ahgora_browser import AhgoraBrowser
from app.infrastructure.db.models import AhgoraEmployeeModel
from app.infrastructure.db.sqlalchemy_repo import SqlAlchemyRepo
from app.services.ahgora_matching import (
    NotInAhgora,
    parse_ahgora_locations,
    pick_option,
    plan_location_clicks,
)
from app.services.sync_service import SyncService
from app.services.task_execution_service import TaskExecutionService

SAVE = "(//button[contains(text(), 'Salvar')])[last()]"


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """A department_to_location.csv written without accents, like Ahgora's are not."""
    (tmp_path / "mappings").mkdir()
    (tmp_path / "mappings" / "department_to_location.csv").write_text(
        '"department_fiorilli","location_ahgora"\n'
        '"FORUM-CEDIDA","Ponto Forum"\n'
        '"VIGILANCIA EM SAUDE","Vigilancia em Saude"\n',
        encoding="latin1",
    )
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "UPDATE_LOCATIONS", True)
    monkeypatch.setattr(settings, "IGNORE_LOCATION_CHANGE_IDS", [])
    monkeypatch.setattr(settings, "EXCEPTIONS_AND_TYPOS", {})
    return tmp_path


def fiorilli(**fields):
    row = {
        "id": "000001",
        "name": "ANA SOUZA",
        "position": "AGENTE",
        "department": "FORUM-CEDIDA",
        "admission_date": "01/02/2010",
        "dismissal_date": None,
        "binding": "EFETIVO",
    }
    return pd.DataFrame([{**row, **fields}])


def ahgora(**fields):
    """The employee as the Ahgora export has them."""
    row = {
        "id": "000001",
        "name": "ANA SOUZA",
        "position": "AGENTE",
        "department": "FORUM-CEDIDA",
        "admission_date": "01/02/2010",
        "dismissal_date": None,
        "location": "Ponto Fórum",
        "scale": "12X36",
    }
    return pd.DataFrame([{**row, **fields}])


async def sync(fiorilli_df, ahgora_export):
    """The update tasks a sync creates, with their payloads."""
    repo = MagicMock()
    repo.save_automation_tasks_batch = AsyncMock()
    repo.add_log = AsyncMock()
    repo.get_job = AsyncMock(return_value=None)
    service = SyncService(repo=repo)
    new, seed, dismissed, changed, leaves = await service._generate_tasks_dfs(
        fiorilli_df, ahgora_export, ahgora_export, pd.DataFrame(), pd.DataFrame()
    )
    await service._create_automation_tasks(
        uuid4(), new, seed, dismissed, changed, leaves
    )
    if not repo.save_automation_tasks_batch.called:
        return []
    return [
        task.payload
        for task in repo.save_automation_tasks_batch.call_args.args[0]
        if task.type == AutomationTaskType.UPDATE_EMPLOYEE
    ]


class FakeAhgoraPage:
    """What the robot touches on Ahgora's employee form: the department <select> and the
    location checkboxes. The position field is a text field here."""

    def __init__(self, departments, locations):
        self.options = {"dados-departamento": ["Selecione", *departments]}
        self.selected = {}
        self.locations = dict(locations)  # label -> checked

    def execute_script(self, script, *args):
        if "Array.from(select.options" in script:
            return self.options.get(args[0])
        if "select.selectedIndex = arguments[1]" in script:
            self.selected[args[0]] = self.options[args[0]][args[1]]
            return None
        labels = list(self.locations)
        if "return boxes.map" in script:
            return [[label, self.locations[label]] for label in labels]
        if "boxes[i][1].click()" in script:
            for index in args[0]:
                self.locations[labels[index]] = not self.locations[labels[index]]
            return None
        raise AssertionError(f"unexpected script: {script[:80]}")

    def robot(self):
        robot = AhgoraBrowser.__new__(AhgoraBrowser)
        robot.driver = MagicMock()
        robot.driver.current_url = "https://app.ahgora.com.br/home"
        robot.driver.execute_script = self.execute_script
        for method in ("wait", "_log", "send_keys", "click_element"):
            setattr(robot, method, MagicMock())
        return robot

    def export(self, department):
        """The employee in the Ahgora export after the robot saved the form."""
        checked = [label for label, on in self.locations.items() if on]
        return ahgora(
            department=self.selected.get("dados-departamento", department),
            location="|".join(checked),
        )


# --- sync, robot, sync -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_update_is_not_created_again_once_the_robot_applied_it(data_dir):
    wanted = fiorilli(department="VIGILANCIA EM SAUDE")
    (payload,) = await sync(wanted, ahgora())
    assert payload["location_expected"] == ["VIGILANCIA EM SAUDE"]

    page = FakeAhgoraPage(
        departments=["FORUM-CEDIDA", "VIGILÂNCIA EM SAÚDE"],
        locations={"Ponto Fórum": True, "Vigilância em Saúde": False},
    )
    robot = page.robot()
    robot.update_employee(payload)

    robot.click_element.assert_any_call(SAVE)
    assert page.selected["dados-departamento"] == "VIGILÂNCIA EM SAÚDE"
    assert page.locations == {"Ponto Fórum": False, "Vigilância em Saúde": True}
    assert await sync(wanted, page.export("FORUM-CEDIDA")) == []


@pytest.mark.asyncio
async def test_location_written_differently_in_the_mapping_is_already_right(data_dir):
    # The mapping says "Ponto Forum"; Ahgora exports "Ponto Fórum"
    assert await sync(fiorilli(), ahgora(location="PONTO  FÓRUM")) == []


@pytest.mark.asyncio
async def test_several_locations_in_the_export(data_dir):
    (payload,) = await sync(fiorilli(), ahgora(location="Ponto Fórum|Defesa Civil"))
    assert payload["location_actual"] == ["DEFESA CIVIL", "PONTO FÓRUM"]
    assert await sync(fiorilli(), ahgora(location="Ponto Fórum")) == []


@pytest.mark.asyncio
async def test_department_missing_in_ahgora_fails_the_task_after_saving_the_rest(
    data_dir,
):
    # Fiorilli's typo: no such department in Ahgora (nor a location mapped to it)
    wanted = fiorilli(name="ANA SOUZA LIMA", department="VIGILACIA EM SAUDE")
    (payload,) = await sync(wanted, ahgora())
    page = FakeAhgoraPage(
        departments=["FORUM-CEDIDA", "VIGILÂNCIA EM SAÚDE"],
        locations={"Ponto Fórum": True},
    )
    robot = page.robot()

    with pytest.raises(
        RuntimeError, match="Departamento 'VIGILACIA EM SAUDE' não existe no Ahgora"
    ):
        robot.update_employee(payload)

    assert "dados-departamento" not in page.selected
    robot.click_element.assert_any_call(SAVE)  # the new name was saved


@pytest.mark.asyncio
async def test_location_missing_in_ahgora_leaves_the_checkboxes_alone(data_dir):
    (payload,) = await sync(fiorilli(), ahgora(location="Forum"))
    # Ahgora calls the mapped "Ponto Forum" just "Forum"
    page = FakeAhgoraPage(
        departments=["FORUM-CEDIDA"],
        locations={"Forum": True, "Defesa Civil": False},
    )

    with pytest.raises(
        RuntimeError, match="Localização 'PONTO FORUM' não existe no Ahgora"
    ):
        page.robot().update_employee(payload)

    assert page.locations == {"Forum": True, "Defesa Civil": False}


# --- the cached Ahgora export ----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("task_ran_after_the_download", [True, False])
async def test_cached_ahgora_export_is_downloaded_again_after_a_task_ran(
    tmp_path, monkeypatch, task_ran_after_the_download
):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "DOWNLOADS_DIR", tmp_path / "downloads")
    monkeypatch.setattr(settings, "USE_CACHED_FILES", True)
    monkeypatch.setattr(settings, "HEADLESS_MODE", True)
    downloaded_at = datetime.now() - timedelta(minutes=1)
    for name in (
        "fiorilli_employees.txt",
        "raw_leaves.txt",
        "raw_vacations.txt",
        "ahgora_employees.csv",
    ):
        (tmp_path / name).write_text("")
        os.utime(tmp_path / name, (downloaded_at.timestamp(),) * 2)

    repo = MagicMock()
    repo.add_log = AsyncMock()
    offset = timedelta(seconds=30 if task_ran_after_the_download else -30)
    repo.get_last_employee_task_at = AsyncMock(return_value=downloaded_at + offset)
    service = SyncService(repo=repo)
    ahgora_browser, fiorilli_browser = MagicMock(), MagicMock()

    with (
        patch("app.services.sync_service.AhgoraBrowser", ahgora_browser),
        patch("app.services.sync_service.FiorilliBrowser", fiorilli_browser),
        patch.object(service, "_run_analysis_and_create_tasks", AsyncMock()),
        patch.object(service, "_validate_ahgora_state", AsyncMock()),
        patch("app.services.sync_service.FileManager.cleanup"),
    ):
        result = await service._execute_sync_logic(
            uuid4(), "f-url", "f-user", "f-pass", "a-url", "a-user", "co", "a-pass"
        )

    assert result.success
    assert (
        ahgora_browser.return_value.download_employees.called
        is task_ran_after_the_download
    )
    fiorilli_browser.assert_not_called()  # tasks do not change Fiorilli


# --- what is saved after a task --------------------------------------------------------


@pytest.mark.asyncio
async def test_saving_a_task_result_keeps_location_and_scale():
    existing = AhgoraEmployeeModel(
        id="000001",
        name="ANA SOUZA",
        position="AGENTE",
        scale="12X36",
        department="FORUM-CEDIDA",
        location="Ponto Fórum",
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=existing)
    session.commit = AsyncMock()

    await SqlAlchemyRepo(session).save_ahgora_employees_batch(
        [{"id": "000001", "name": "ANA SOUZA", "department": "VIGILÂNCIA EM SAÚDE"}]
    )

    assert existing.department == "VIGILÂNCIA EM SAÚDE"
    assert (existing.location, existing.scale) == ("Ponto Fórum", "12X36")
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_saving_a_new_employee_adds_it():
    session = MagicMock()
    session.get = AsyncMock(return_value=None)
    session.commit = AsyncMock()

    await SqlAlchemyRepo(session).save_ahgora_employees_batch(
        [{"id": "000002", "name": "BIA", "admission_date": "01/02/2010"}]
    )

    (added,) = session.add.call_args.args
    assert (added.id, added.name, added.admission_date) == (
        "000002",
        "BIA",
        datetime(2010, 2, 1),
    )


@pytest.mark.asyncio
async def test_update_result_saves_the_new_location(data_dir):
    repo = MagicMock()
    repo.save_ahgora_employees_batch = AsyncMock()

    await TaskExecutionService(repo)._update_ahgora_state(
        AutomationTaskType.UPDATE_EMPLOYEE,
        {
            "id": "000001",
            "name_expected": "ANA SOUZA",
            "department_expected": "VIGILANCIA EM SAUDE",
            "location_expected": ["VIGILANCIA EM SAUDE"],
        },
    )

    ((saved,),) = repo.save_ahgora_employees_batch.call_args.args
    assert saved["location"] == "VIGILANCIA EM SAUDE"
    assert "scale" not in saved


@pytest.mark.asyncio
async def test_add_result_saves_the_mapped_location(data_dir):
    repo = MagicMock()
    repo.save_ahgora_employees_batch = AsyncMock()

    await TaskExecutionService(repo)._update_ahgora_state(
        AutomationTaskType.ADD_EMPLOYEE,
        {"id": "000002", "name": "BIA", "department": "FORUM-CEDIDA"},
    )

    ((saved,),) = repo.save_ahgora_employees_batch.call_args.args
    assert saved["location"] == "PONTO FORUM"


# --- matching rules --------------------------------------------------------------------


@pytest.mark.parametrize(
    "options, value, expected",
    [
        (["Selecione", "VIGILÂNCIA EM SAÚDE"], "vigilancia  em saude", 1),
        (["FORUM-CEDIDA (123)"], "FORUM-CEDIDA", 0),  # the only one containing it
        (["UBS CIDADE JARDIM", "UBS CIDADE JARDIM II"], "UBS CIDADE JARDIM", 0),
        (["ADMINISTRAÇÃO-SAÚDE", "VIGILÂNCIA EM SAÚDE"], "SAUDE", None),  # ambiguous
        (["VIGILÂNCIA EM SAÚDE"], "VIGILACIA EM SAUDE", None),  # typo
        (["FORUM"], "", None),
    ],
)
def test_pick_option(options, value, expected):
    assert pick_option(options, value) == expected


def test_location_clicks_check_exactly_the_mapped_ones():
    labels = [("Ponto CAPS", False), ("Ponto CAPS AD", True), ("Ponto Fórum", True)]
    # "Ponto CAPS AD" contains "Ponto CAPS" but is another place
    assert plan_location_clicks(labels, ["PONTO CAPS"]) == [0, 1, 2]
    assert plan_location_clicks(labels, ["PONTO FORUM", "PONTO CAPS AD"]) == []


def test_location_clicks_refuse_a_location_ahgora_does_not_have():
    with pytest.raises(NotInAhgora, match="'PONTO FORUM'"):
        plan_location_clicks([("Forum", True)], ["PONTO FORUM"])


@pytest.mark.parametrize(
    "value, expected",
    [
        ("Ponto Fórum|Defesa Civil", ["DEFESA CIVIL", "PONTO FÓRUM"]),
        ("A; B", ["A", "B"]),
        ("['B', 'A']", ["A", "B"]),
        ("", []),
        (None, []),
    ],
)
def test_parse_ahgora_locations(value, expected):
    assert parse_ahgora_locations(value) == expected
