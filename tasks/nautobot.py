"nautobot-specific tasks"

import os
from typing import Annotated, List
import logging
import time
from subprocess import CalledProcessError
from pathlib import Path
from threading import Thread

import typer
from task_runner import REPO_ROOT, run, sudo
from . import pipx_raw

PROD_SERVICES = ["nautobot", "nautobot-scheduler", "nautobot-worker"]
DEV_SERVICES = ["nautobot-dev", "nautobot-dev-scheduler", "nautobot-dev-worker"]

PROD_API_SESSION = None
DEV_API_SESSION = None

logger = logging.getLogger(__name__)


def _get_api_session(dev: bool = False):
    from requests import Session
    from urllib.parse import urljoin

    if dev:
        global DEV_API_SESSION
        if DEV_API_SESSION:
            return DEV_API_SESSION
        cmd = "passage uoft-nautobot-cli-dev"
    else:
        global PROD_API_SESSION
        if PROD_API_SESSION:
            return PROD_API_SESSION
        cmd = "passage shared/uoft-nautobot-cli"
    
    try:
        conf = run(cmd, cap=True).splitlines()
    except CalledProcessError:
        raise Exception(f"Could not retrieve nautobot API token from {cmd}!")

    base_url = conf[0].partition("'")[2].rpartition("'")[0]
    token = conf[1].partition("'")[2].rpartition("'")[0]

    class NautobotSession(Session):
        def request(self, method, url, *args, **kwargs):
            joined_url = urljoin(base_url, url)
            return super().request(method=method, url=joined_url, *args, **kwargs)

    s = NautobotSession()
    s.headers["Authorization"] = f"Token {token}"
    s.headers["Accept"] = "application/json"
    s.headers["Content-Type"] = "application/json"
    if dev:
        DEV_API_SESSION = s
    else:
        PROD_API_SESSION = s
    return s


def server(args: Annotated[List[str] | None, typer.Argument()] = None):
    """run a given nautobot-server subcommand"""
    if args is None:
        args = []

    os.environ["NAUTOBOT_ROOT"] = str(REPO_ROOT / "projects/nautobot/.dev_data")
    from unittest.mock import patch

    with patch("sys.argv", ["nautobot-server", *args]):
        from nautobot.core.cli import main

        main()


def prod_server(args: list[str]):
    """run a given nautobot-server subcommand against the prod server"""
    sudo(
        f"direnv exec . nautobot-server {' '.join(args)}",
        user="nautobot",
        cwd="/opt/nautobot",
    )


def start(args: Annotated[List[str] | None, typer.Argument()] = None):
    """start nautobot dev server"""
    all_args = ["runserver", "--noreload"]
    if args is not None:
        all_args.extend(args)
    server(all_args)


def worker(args: Annotated[List[str] | None, typer.Argument()] = None):
    """start nautobot dev worker instance"""
    all_args = ["celery", "worker", "--loglevel", "DEBUG"]
    if args is not None:
        all_args.extend(args)
    server(all_args)


def worker_and_server():
    """start both the nautobot dev server and worker instances"""
    server_thread = Thread(target=start, name="nautobot-server")
    worker_thread = Thread(target=worker, name="nautobot-worker")

    server_thread.start()
    # give the server a few seconds to start up before starting the worker
    # otherwise they both try to import nautobot_config at the same time
    # and things break
    time.sleep(5)
    worker_thread.start()
    logger.info("Nautobot server and worker are running. Press Ctrl+C to stop.")
    worker_thread.join()
    server_thread.join()


def run_script(path: str):
    """run a custom script against the dev nautobot instance"""
    server(["shell", "--command", f'__import__("runpy").run_path("{path}", init_globals=globals())'])


def db_command(cmd: str):
    """run a SQL command against the dev db using nautobot-server dbshell"""
    server(["dbshell", "--", f"--command={cmd}"])


def systemd(
    action: Annotated[
        str,
        typer.Argument(help="any valid systemd action, or the special actions 'edit' and 'tail'"),
    ],
    prod: Annotated[
        bool,
        typer.Option(help="Run this systemd task against the production systemd services"),
    ] = False,
):
    """
    Run systemd commands on nautobot services
    """

    services = PROD_SERVICES if prod else DEV_SERVICES
    if action == "edit":
        services = " ".join([f"/etc/systemd/system/{s}.service" for s in services])
        run(f"sudoedit {services}")
    elif action == "tail":
        services = " ".join([f"-u {s}" for s in services])
        sudo(f"journalctl -f {services}")
    else:
        sudo(f"systemctl -n 0 {action} {' '.join(services)}")


def prod_shell():
    """start a shell as the prod app user"""
    sudo("bash", user="nautobot", login=True, cwd="/opt/nautobot")


def prod_nbshell():
    """start a nautobot shell as the prod app user"""
    prod_server(["nbshell"])


NAUTOBOT_CFG = "/opt/nautobot/nautobot_config.py"
NAUTOBOT_VENV = "/opt/pipx/venvs/nautobot"


def deploy_to_prod():
    """build and deploy the current code to prod"""
    run("pants package :: --filter-target-type=python_distribution")  # if package is already built, this is a no-op

    systemd("stop", prod=True)

    # Back up existing installation
    sudo(f"cp -f {NAUTOBOT_CFG} {NAUTOBOT_CFG}.bak")
    sudo(f"cp -rf {NAUTOBOT_VENV} {NAUTOBOT_VENV}.bak")
    run("/opt/backups/db/actions backup", cap=True)

    # Deploy new
    sudo(
        "install --backup=never "
        "--owner=nautobot --group=nautobot --mode=644 "
        "projects/nautobot/.dev_data/nautobot_config.py "
        f"{NAUTOBOT_CFG}"
    )
    pipx_raw("inject nautobot uoft_nautobot", exclude_from_constraints=["nautobot"])
    prod_server(["post_upgrade"])

    systemd("start", prod=True)
    systemd("status", prod=True)


def revert_deployment():
    systemd("stop", prod=True)

    sudo(cmd=f"rm -rf {NAUTOBOT_VENV}")
    sudo(cmd=f"mv {NAUTOBOT_VENV}.bak {NAUTOBOT_VENV}")
    sudo(f"rm -f {NAUTOBOT_CFG}")
    sudo(f"mv {NAUTOBOT_CFG}.bak {NAUTOBOT_CFG}")
    run("/opt/backups/db/actions restore", cap=True)
    prod_server(["post_upgrade"])

    systemd("start", prod=True)
    systemd("status", prod=True)


def spot_check(dev: bool = False):
    """run a few spot-checks against the prod nautobot instance to make sure things are working"""
    s = _get_api_session(dev)


    def test_aruba_blocklist_plugin():
        r = s.get("api/plugins/uoft/aruba-blocklist/")
        r.raise_for_status()
        data = r.json()
        assert isinstance(data, list) and len(data) > 0, "No aruba blocklist entries found"
        r = s.delete("api/plugins/uoft/aruba-blocklist/", json={"mac-address": "de:ad:be:ef:00:00"})
        r.raise_for_status()
        data = r.json()
        assert "detail" in data, "No detail message returned from aruba blocklist delete"
    test_aruba_blocklist_plugin()

    def test_git_repo_sync():
        r = s.get("api/extras/git-repositories/", params={"name": "golden_config_templates"})
        r.raise_for_status()
        repo = r.json()["results"][0]
        r = s.get("api/extras/jobs/", params={"name": "Git Repository: Sync"})
        r.raise_for_status()
        job_id = r.json()["results"][0]["id"]
        r = s.post(
            f"api/extras/jobs/{job_id}/run/",
            json=dict(data={"repository": repo["id"]}),
        )
        try:
            r.raise_for_status()
        except Exception as e:
            logger.error("Failed to start git repo sync job:")
            logger.error(r.text)
            raise e
        job_result_id = r.json()["job_result"]["id"]
        while True:
            time.sleep(1)
            r = s.get(f"api/extras/job-results/{job_result_id}/")
            r.raise_for_status()
            job_result = r.json()
            if job_result["status"]["value"] == "SUCCESS":
                break
            elif job_result["status"]["value"] == "FAILURE":
                raise Exception("Git repo sync job failed!")
            logger.info("Waiting for git repo sync job to complete...")
    test_git_repo_sync()

    def test_golden_config_intended():
        r = s.get("api/extras/jobs/", params={"name": "Generate Intended Configurations"})
        r.raise_for_status()
        job_id = r.json()["results"][0]["id"]
        r = s.post(
            f"api/extras/jobs/{job_id}/run/",
            json=dict(
                data={
                    "device": ["2994ba2a-2aff-44b9-b787-67dfa00255b9"],
                    "fail_job_on_task_failure": True,
                }
            ),
        )
        try:
            r.raise_for_status()
        except Exception as e:
            logger.error("Failed to start intended config job:")
            logger.error(r.text)
            raise e
        job_result_id = r.json()["job_result"]["id"]
        while True:
            time.sleep(1)
            r = s.get(f"api/extras/job-results/{job_result_id}/")
            r.raise_for_status()
            job_result = r.json()
            if job_result["status"]["value"] == "SUCCESS":
                break
            assert job_result["status"]["value"] != "FAILURE", "Intended Config job failed!"
            logger.info("Waiting for intended config job to complete...")
    try:
        test_golden_config_intended()
    except AssertionError:
        pass # first golden config job run on a cold start always fails
    test_golden_config_intended()


    # port activation job
    def test_port_activation_job():
        r = s.get("api/extras/jobs/", params={"name": "Helpdesk Port Activation"})
        r.raise_for_status()
        job_id = r.json()["results"][0]["id"]
        r = s.post(
            f"api/extras/jobs/{job_id}/run/",
            json=dict(
                data={
                    "device": "a2-testlab",
                    "extra_data": None,
                    "interface": "GigabitEthernet0/5",
                    "port_label": "testlab-mac-mini",
                    "role": "Desktop PC",
                }
            ),
        )
        try:
            r.raise_for_status()
        except Exception as e:
            logger.error("Failed to start port activation job:")
            logger.error(r.text)
            raise e
        job_result_id = r.json()["job_result"]["id"]
        while True:
            time.sleep(1)
            r = s.get(f"api/extras/job-results/{job_result_id}/")
            r.raise_for_status()
            job_result = r.json()
            if job_result["status"]["value"] == "SUCCESS":
                break
            elif job_result["status"]["value"] == "FAILED":
                raise Exception("Port activation job failed!")
            logger.info("Waiting for port activation job to complete...")
    test_port_activation_job()
    
    logger.info("Spot checks passed!")


def prod_update_templates():
    """update the prod templates from the current code"""
    repo_path = "projects/nautobot/uoft_nautobot/tests/fixtures/_private/.gitlab_repo"
    run("git add .", cwd=repo_path)
    run("git commit -m 'update templates'", cwd=repo_path, check=False)
    run("git push", cwd=repo_path)
    s = _get_api_session()
    repos = s.get("api/extras/git-repositories").json()["results"]
    templates_repo = next(r for r in repos if r["name"] == "golden_config_templates")
    logger.info(f"Triggering sync of templates repo: {templates_repo['name']}")
    s.post(f"api/extras/git-repositories/{templates_repo['id']}/sync/")
    while True:
        time.sleep(0.5)
        latest_job = s.get("api/extras/job-results/?limit=1").json()["results"][0]
        if latest_job["name"] != "golden_config_templates":
            logger.info("Waiting for 'golden_config_templates' job to complete")
            continue
        if latest_job["status"]["value"] == "completed":
            logger.info("Job completed")
            break


def db_refresh():
    """refresh the dev db from the prod db"""
    try:
        run("/opt/backups/db/actions sync_prod_to_dev", cap=True)
    except CalledProcessError as e:
        if "is being accessed by other users" in e.stderr:
            print("Dev DB is locked. shut down the dev server and try again")
            exit(1)
    db_command("UPDATE extras_gitrepository SET branch='dev' WHERE name='nautobot_data';")
    server(["post_upgrade"])


def refresh_graphql_schema(repo: str | None = None):  # type: ignore
    """
    Rebuild local graphql schema file from running models.
    Should be done after every nautobot update, and every
    time a custom field is created or modified
    """
    if repo:
        repo_path = Path(repo)
    else:
        repo_path = REPO_ROOT / "projects/nautobot/uoft_nautobot/tests/fixtures/_private/.gitlab_repo"
    server(
        f"graphql_schema --out {repo_path}/graphql/_schema.graphql".split()  # type: ignore
    )


def curl_as(endpoint: str, user: str = "me", prod: bool = False, method="GET"):
    """curl an endpoint as either myself, or another nautobot user, for testing"""
    if user == "me":
        token = os.environ["MY_API_TOKEN"]
    else:
        token = os.environ["HELPDESK_API_TOKEN"]
    if prod:
        url = "https://engine.netmgmt.utsc.utoronto.ca/api"
    else:
        url = "https://dev.engine.netmgmt.utsc.utoronto.ca/api"
    run(
        f"curl -H 'Authorization: Token {token}' -H 'Accept: application/json;' "
        + f"-H 'Content-Type: application/json' -X {method} {url}/{endpoint}"
    )


def rebase_nautobot_custom_fork():
    # this is way too sketchy to try and automate, so i'm just gonna remind myself how to do it
    from uoft.core import txt

    print(
        txt("""
        cd custom-forks/nautobot
        git fetch upstream
        git checkout v<latest_nautobot_version>
        git am -3 <../_patches/nautobot/<patches to apply>

        # if you get any errors:
        # open up the conflicting files, 
        # resolve them with VS Code merge editor
        git am --continue      

        # repeat until all patches are applied
        # If there were any conflicts to resolve, regenerate the patches with conflicts resolved
        git format-patch -<number of commits you've applied> -o ../_patches/nautobot/ HEAD

        # as a final step, we need to merge in our custom vlan_group migration
        # into the migration tree
        code nautobot/dcim/migrations/9999_merge_dvg_with_latest.py
        # update the first dependency to the latest dcim migration

        # Finally, force-reset the utsc-custom branch to the new nautobot version
        git branch -D utsc-custom
        git checkout -b utsc-custom
        git push --force-with-lease --set-upstream origin utsc-custom      
        """)
    )


def test_port_activation_mac():
    run("scp projects/scripts/uoft_scripts/nautobot/port_activation.py testlab-mac-mini:~/")
    try:
        run(
            "ssh -L 5678:localhost:5678 -t testlab-mac-mini 'bash -lc \"sudo uv run --script "
            "/Users/alex/port_activation.py\"'"
        )
    except CalledProcessError as e:
        print("Port activation script exited with code", e.returncode)


def test_port_activation_mac_compiled():
    run("scp projects/scripts/uoft_scripts/nautobot/port_activation.py testlab-mac-mini:~/")
    try:
        run("ssh -L 5678:localhost:5678 -t testlab-mac-mini ./port-activation --interface en0")
    except CalledProcessError as e:
        print("Port activation script exited with code", e.returncode)


def package_port_activation_mac():
    run("scp projects/scripts/uoft_scripts/nautobot/port_activation.py testlab-mac-mini:~/")
    run("ssh testlab-mac-mini ./build_pex.sh")
    run("ssh testlab-mac-mini './science lift build'")


def push_port_activation_package():
    run(
        "lftp -f <(printf '"
        "set ftp:ssl-force yes\n"
        "set ftp:ssl-auth TLS\n"
        "set ftp:ssl-protect-data yes\n"
        "set ftp:ssl-protect-list yes\n"
        "set ftp:passive-mode yes\n"
        "set ssl:verify-certificate no\n"
        "open ftp://hive.utsc.utoronto.ca\n"
        "user trembl94\n"
        f"put -O public {REPO_ROOT}/dist/apps/port-activation"
        "')",
        executable="/bin/bash",
        cap=False,
    )
