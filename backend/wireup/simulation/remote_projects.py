import asyncio

from fastapi import HTTPException
from backend.wireup.simulation.remote_simulation import RemoteSimulationClient, RemoteSimulationError, BOARD_IDS


class RemoteProjectRuntimes:
    def __init__(self, client_factory=RemoteSimulationClient.from_env):
        self.client_factory = client_factory
        self.sessions = {}  # Now stores {(user_id, project_id): session} for user isolation
        self.lock = asyncio.Lock()

    async def shutdown(self):
        sessions = list(self.sessions.items())
        try:
            async with self.client_factory() as client:
                for session_key, session in sessions:
                    try:
                        await client.stop(session)
                        self.sessions.pop(session_key, None)
                    except RemoteSimulationError:
                        continue
        except RemoteSimulationError:
            pass

    async def command(self, project, name, artifact=None, user_id=None):
        if project['board'] not in BOARD_IDS:
            raise HTTPException(503, 'This board has no implemented remote emulator adapter.')
        
        # Create session key with user_id for isolation
        project_id = project['id']
        session_key = (user_id, project_id) if user_id else project_id
        
        try:
            async with self.lock:
                async with self.client_factory() as client:
                    if name == 'run_simulation':
                        # If session exists, stop it first (auto-cleanup on page reload)
                        existing_session = self.sessions.get(session_key)
                        if existing_session:
                            try:
                                await client.stop(existing_session)
                            except RemoteSimulationError:
                                pass  # Session may have already expired on remote server
                            self.sessions.pop(session_key, None)
                        
                        capabilities = await client.capabilities()
                        supported = capabilities.get('boards', [])
                        if project['board'] not in supported and not any(isinstance(item, dict) and item.get('id') == project['board'] and item.get('available') for item in supported):
                            raise HTTPException(503, 'The remote emulator does not advertise this board as available.')
                        result = await client.start(project['board'], artifact.get('program') or artifact.get('bin', ''))
                        session = result.get('id') or result.get('session_id')
                        if not session:
                            raise RemoteSimulationError('Remote emulator did not return a session ID.')
                        # The remote QEMU API reports lifecycle under `status`;
                        # accept `state` too for compatible older adapters.
                        if result.get('status', result.get('state')) != 'running':
                            await client.stop(session)
                            raise RemoteSimulationError('Remote emulator did not acknowledge a running session.')
                        self.sessions[session_key] = session
                        return result
                    session = self.sessions.get(session_key)
                    if not session:
                        raise HTTPException(409, 'No remote simulation is running for this project.')
                    if name == 'stop_simulation':
                        result = await client.stop(session)
                        self.sessions.pop(session_key, None)
                        return result
                    return await client.results(session)
        except RemoteSimulationError as error:
            raise HTTPException(503, str(error)) from None


remote_projects = RemoteProjectRuntimes()
