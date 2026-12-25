"""CLI-owned monitor lifecycle; the monitor never owns robot services."""
from __future__ import annotations

from pathlib import Path
import logging
import signal
import threading
import time

from uni_robot_agent.artifacts.run import write_json_atomic
from uni_robot_agent.services.hosting import HttpServer
from .media import SnapshotReader
from .server import Collection, create_monitor_app, discover

logger = logging.getLogger(__name__)


class LiveMonitor:
    def __init__(self, args, directory):
        self.root = Path(directory).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.args = args
        self.record = dict(state='starting', started_at=time.time(), heartbeat_at=time.time(), integration=args.integration,
            model=args.model, task=getattr(args, 'task', None) or args.integration,
            episode_timeout_s=args.episode_timeout_s)
        self.collection = Collection([self.root])
        self.server = HttpServer(create_monitor_app(self.collection), args.monitor_host, args.monitor_port)
        self.stop_event = threading.Event()
        self.thread = None
        self.closed = False
        self.url = None
        self.lock = threading.RLock()

    def start(self):
        self.update()
        try:
            self.server.start_background()
            self.thread = threading.Thread(target=self._sample, name='monitor-preview', daemon=True)
            self.thread.start()
        except BaseException:
            self.close()
            raise
        print(f'Monitor: {self.server.url}\nReplay: uni-robot-agent monitor --run-dir {self.root}', flush=True)
        return self

    def update(self, **fields):
        with self.lock:
            self.record.update(fields)
            write_json_atomic(self.root / 'monitor.json', self.record)

    def attach(self, url):
        self.url = url
        self.update(state='running')

    def _sample(self):
        reader = None
        warned = False
        try:
            while not self.stop_event.is_set():
                if self.url:
                    try:
                        if reader is None:
                            reader = SnapshotReader(self.url, self.root)
                        info = reader.poll(self.stop_event)
                        if info is not None and not self.stop_event.is_set():
                            self.update(max_episode_steps=getattr(info.environment, 'max_episode_steps', None), instruction=info.task)
                        warned = False
                    except Exception as error:
                        if not warned:
                            logger.info('Monitor preview unavailable: %s', error)
                            warned = True
                if not self.stop_event.is_set():
                    self.update(heartbeat_at=time.time())
                self.stop_event.wait(1)
        finally:
            if reader is not None:
                reader.close()

    def close(self, state='finished', error=None):
        if self.closed:
            return
        self.closed = True
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(5)
        self.update(state=state, finished_at=time.time(), error=error)
        self.collection.closing.set()
        self.server.stop()


def serve_directories(args):
    read_only = bool(getattr(args, 'read_only', False))
    run_dirs = list(getattr(args, 'run_dir', None) or [])
    if not run_dirs and not read_only:
        default_runs = Path('runs').resolve()
        default_runs.mkdir(parents=True, exist_ok=True)
        run_dirs = [default_runs]
    roots = discover(run_dirs, allow_empty=not read_only)
    if not roots and read_only:
        raise ValueError('No result.json, trajectory.jsonl or monitor.json found under the specified directories')
    service_manager = None
    scenario_store = None
    run_manager = None
    if not read_only:
        from uni_robot_agent.services.deployment.run_manager import TaskRunManager
        from uni_robot_agent.services.deployment.scenario_store import ScenarioStore
        from uni_robot_agent.services.deployment.service_manager import ServiceManager
        config_dir = getattr(args, 'service_config_dir', None) or Path('.web_services')
        service_manager = ServiceManager(config_dir=config_dir, work_dir=Path.cwd())
        scenario_store = ScenarioStore(config_dir=config_dir)
        run_manager = TaskRunManager(scenario_store, service_manager, runs_root=run_dirs[0], work_dir=Path.cwd())
    collection = Collection(roots, archive_scopes=run_dirs, source_paths=run_dirs)
    server = HttpServer(
        create_monitor_app(
            collection,
            service_manager=service_manager,
            scenario_store=scenario_store,
            run_manager=run_manager,
        ),
        args.host,
        args.port,
    )
    stopped = threading.Event()
    previous = {s: signal.signal(s, lambda *_: stopped.set()) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        server.start_background()
        mode = 'read-only' if read_only else 'monitor + scenarios + service manager'
        print(f'Monitor: {server.url} ({len(roots)} runs; {mode})', flush=True)
        if not read_only:
            print(f'Scenarios: {server.url}/scenarios', flush=True)
            print(f'Services: {server.url}/services', flush=True)
        while not stopped.wait(.5):
            pass
    finally:
        collection.closing.set()
        if run_manager is not None:
            run_manager.shutdown_all()
        if service_manager is not None:
            service_manager.shutdown_all()
        server.stop()
        for signum, handler in previous.items():
            signal.signal(signum, handler)
