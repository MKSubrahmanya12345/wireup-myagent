"""SQLAlchemy models for multi-tenant WireUp."""

import uuid
from datetime import datetime, timezone
from sqlalchemy import CHAR, Column, String, Boolean, DateTime, Integer, Float, ForeignKey, Text, Index, JSON
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as _PG_UUID
from sqlalchemy.orm import relationship
from sqlalchemy.types import TypeDecorator
from backend.wireup.core.database import Base


class GUID(TypeDecorator):
    """Portable UUID column.

    PostgreSQL keeps its native UUID type (identical DDL and behaviour to before).
    Any other dialect — the desktop app's SQLite file, tests — stores the value as
    CHAR(32) bare hex and converts at the boundary, so `uuid.uuid4` defaults bind
    cleanly and existing `.hex` rows keep matching.
    """

    impl = CHAR
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == 'postgresql':
            return dialect.type_descriptor(_PG_UUID(as_uuid=True))
        return dialect.type_descriptor(CHAR(32))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if dialect.name == 'postgresql':
            return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
        # Bare hex, exactly what SQLAlchemy's postgresql.UUID emits on SQLite
        # and what the existing raw-SQL rows (`uuid.uuid4().hex`) already hold.
        if isinstance(value, uuid.UUID):
            return value.hex
        text = str(value)
        return uuid.UUID(text).hex if '-' in text else text.lower()

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


UUID = GUID()
# JSONB on Postgres, plain JSON everywhere else (both serialize dict/list).
JSONB_SQLITE = JSONB().with_variant(JSON(), 'sqlite')


def utc_now():
    """Get current UTC timestamp."""
    return datetime.now(timezone.utc)


class User(Base):
    """User account model."""
    __tablename__ = 'users'

    id = Column(UUID, primary_key=True, default=uuid.uuid4)
    email = Column(String(255), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    full_name = Column(String(255))
    role = Column(String(20), default='user', nullable=False)  # 'user' or 'admin'
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    # --- access approval -------------------------------------------------
    # 'approved' | 'pending' | 'rejected'.
    # Existing rows default to 'approved': every account that could sign in
    # before this column existed must keep signing in. Only the public
    # request-access endpoint creates a 'pending' row, and an administrator
    # approves it, which also resets the password to the shared approval
    # password so the operator can hand the account over in one step.
    approval_status = Column(String(20), default='approved', nullable=False, index=True)
    approved_at = Column(DateTime(timezone=True))
    approved_by = Column(String(255))
    requested_at = Column(DateTime(timezone=True))

    # --- paid-usage budget ------------------------------------------------
    # Total lifetime USD ceiling for metered (AWS Bedrock) agent usage.
    # NULL means "use the deployment default" (WIREUP_DEFAULT_BUDGET_USD);
    # -1 means unlimited; 0 means the account may not spend at all.
    # This is a *total*, never a top-up: raising it from 10 to 15 gives the
    # account a 15 USD lifetime ceiling regardless of what it already spent.
    aws_budget_usd = Column(Float)

    # Relationships
    projects = relationship('Project', back_populates='user', cascade='all, delete-orphan')
    chat_messages = relationship('ChatMessage', back_populates='user', cascade='all, delete-orphan')
    sessions = relationship('Session', back_populates='user', cascade='all, delete-orphan')
    beta_events = relationship('BetaEvent', back_populates='user', cascade='all, delete-orphan')
    beta_feedback = relationship('BetaFeedback', back_populates='user', cascade='all, delete-orphan')

    def __repr__(self):
        return f'<User {self.email} ({self.role})>'


class Session(Base):
    """User session for token tracking (optional, for token revocation)."""
    __tablename__ = 'sessions'

    id = Column(UUID, primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    token_hash = Column(String(255), nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)

    # Relationships
    user = relationship('User', back_populates='sessions')

    # Indexes
    __table_args__ = (
        Index('ix_sessions_user_id', 'user_id'),
        Index('ix_sessions_expires_at', 'expires_at'),
    )

    def __repr__(self):
        return f'<Session user_id={self.user_id} expires={self.expires_at}>'


class Project(Base):
    """Hardware project model (migrated from JSON files)."""
    __tablename__ = 'projects'

    # Keep original UUID format for compatibility
    id = Column(String(32), primary_key=True)
    user_id = Column(UUID, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    name = Column(String(255), nullable=False)
    board = Column(String(50), nullable=False)
    revision = Column(Integer, default=1, nullable=False)
    
    # Store circuit data as JSONB for flexibility
    # Contains: components, wires, firmware, compiler, history, _undo, _artifacts
    data = Column(JSONB_SQLITE, nullable=False, default=dict)
    
    runtime_token = Column(String(128))
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    # Relationships
    user = relationship('User', back_populates='projects')
    chat_messages = relationship('ChatMessage', back_populates='project', cascade='all, delete-orphan')

    # Indexes
    __table_args__ = (
        Index('ix_projects_user_id', 'user_id'),
        Index('ix_projects_updated_at', 'updated_at'),
    )

    def __repr__(self):
        return f'<Project {self.id} "{self.name}" user={self.user_id}>'


class AgentThread(Base):
    """One saved conversation with the OpenCode agent box.

    `box_session_id` is a cache: OpenCode loses sessions on every restart (no
    disk on a free instance), so the bridge replaces it and the history stays.
    """

    __tablename__ = 'agent_threads'

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    owner = Column(String(120), nullable=False, index=True)
    title = Column(String(200))
    box_session_id = Column(String(120))
    # Workspace this conversation belongs to (cost attribution). Message rows
    # carry their own project_id too: a thread opened from /agent can in
    # principle be prompted against different projects over its life.
    project_id = Column(String(64), index=True)
    project_name = Column(String(200))
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    messages = relationship('AgentMessage', back_populates='thread', cascade='all, delete-orphan')

    __table_args__ = (
        Index('ix_agent_threads_owner_updated', 'owner', 'updated_at'),
        Index('ix_agent_threads_box_session_id', 'box_session_id'),
    )

    def __repr__(self):
        return f'<AgentThread {self.id} owner={self.owner}>'


class AgentMessage(Base):
    """One saved turn of an agent conversation (append only).

    Assistant rows double as the per-prompt usage ledger: the token counts
    and estimated cost OpenCode reported for that turn (summed across its
    multi-step assistant messages). That is what the admin usage dashboard
    aggregates per prompt / chat / project / user.
    """

    __tablename__ = 'agent_messages'

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    thread_id = Column(String(36), ForeignKey('agent_threads.id', ondelete='CASCADE'), nullable=False, index=True)
    role = Column(String(20), nullable=False)
    text = Column(Text, nullable=False, default='')
    model = Column(String(200))
    tools = Column(JSONB_SQLITE, default=list)
    error = Column(Text)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    # --- usage / cost attribution (assistant turns) ---
    project_id = Column(String(64), index=True)
    project_name = Column(String(200))
    provider = Column(String(80))
    input_tokens = Column(Integer, nullable=False, default=0)
    output_tokens = Column(Integer, nullable=False, default=0)
    reasoning_tokens = Column(Integer, nullable=False, default=0)
    cache_read_tokens = Column(Integer, nullable=False, default=0)
    cache_write_tokens = Column(Integer, nullable=False, default=0)
    # Estimated USD for the turn; NULL when neither OpenCode nor the local
    # price table could price it (tokens are still exact in that case).
    cost_usd = Column(Float)

    thread = relationship('AgentThread', back_populates='messages')

    __table_args__ = (
        Index('ix_agent_messages_thread_created', 'thread_id', 'created_at'),
        Index('ix_agent_messages_created', 'created_at'),
        Index('ix_agent_messages_project', 'project_id'),
    )

    def __repr__(self):
        return f'<AgentMessage {self.role} thread={self.thread_id}>'


class ChatMessage(Base):
    """Chat message history."""
    __tablename__ = 'chat_messages'

    id = Column(UUID, primary_key=True, default=uuid.uuid4)
    project_id = Column(String(32), ForeignKey('projects.id', ondelete='CASCADE'), nullable=True)  # Nullable for standalone chats
    user_id = Column(UUID, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    role = Column(String(20), nullable=False)  # 'user' or 'assistant'
    content = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)

    # Relationships
    user = relationship('User', back_populates='chat_messages')
    project = relationship('Project', back_populates='chat_messages')

    # Indexes
    __table_args__ = (
        Index('ix_chat_messages_project_id', 'project_id'),
        Index('ix_chat_messages_user_id', 'user_id'),
        Index('ix_chat_messages_created_at', 'created_at'),
    )

    def __repr__(self):
        return f'<ChatMessage {self.role} project={self.project_id}>'


class BetaEvent(Base):
    """Structured, privacy-minimized beta product and reliability event."""
    __tablename__ = 'beta_events'

    id = Column(UUID, primary_key=True, default=uuid.uuid4)
    client_event_id = Column(UUID, nullable=True)
    user_id = Column(UUID, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)
    session_id = Column(String(36), nullable=True)
    event_name = Column(String(40), nullable=False)
    route = Column(String(200), nullable=False, default='/')
    properties = Column(JSONB_SQLITE, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)

    user = relationship('User', back_populates='beta_events')

    __table_args__ = (
        Index('ix_beta_events_client_event_id', 'client_event_id', unique=True),
        Index('ix_beta_events_created_at', 'created_at'),
        Index('ix_beta_events_user_created', 'user_id', 'created_at'),
        Index('ix_beta_events_name_created', 'event_name', 'created_at'),
    )


class BetaFeedback(Base):
    """Explicit beta feedback submitted by an authenticated tester."""
    __tablename__ = 'beta_feedback'

    id = Column(UUID, primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    category = Column(String(24), nullable=False)
    rating = Column(Integer, nullable=True)
    message = Column(Text, nullable=False)
    route = Column(String(200), nullable=False, default='/')
    status = Column(String(20), nullable=False, default='new')
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)

    user = relationship('User', back_populates='beta_feedback')

    __table_args__ = (
        Index('ix_beta_feedback_created_at', 'created_at'),
        Index('ix_beta_feedback_status_created', 'status', 'created_at'),
    )


class HostedApp(Base):
    """Public or unlisted live-hosted WireUp Full-Stack companion web app."""
    __tablename__ = 'hosted_apps'

    id = Column(String(36), primary_key=True, default=lambda: uuid.uuid4().hex)
    slug = Column(String(80), unique=True, nullable=False)
    project_id = Column(String(32), nullable=False)
    owner_id = Column(String(120), nullable=False, default='local')
    title = Column(String(200), nullable=False)
    description = Column(Text, nullable=False, default='')
    board = Column(String(64), nullable=False, default='arduino-uno')
    baud_rate = Column(Integer, nullable=False, default=9600)
    files = Column(JSONB_SQLITE, nullable=False, default=dict)
    bundle_html = Column(Text, nullable=False, default='')
    firmware_hex = Column(Text, nullable=True)
    firmware_source = Column(Text, nullable=True)
    allow_flash = Column(Boolean, nullable=False, default=True)
    is_public = Column(Boolean, nullable=False, default=True)
    revision = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    __table_args__ = (
        Index('ix_hosted_apps_slug', 'slug', unique=True),
        Index('ix_hosted_apps_project_id', 'project_id'),
        Index('ix_hosted_apps_owner_id', 'owner_id'),
        Index('ix_hosted_apps_updated_at', 'updated_at'),
    )

    def __repr__(self):
        return f'<HostedApp {self.slug} project={self.project_id}>'


class PhysicalPrototype(Base):
    """Physical/physics prototype derived from a WireUp hardware project."""
    __tablename__ = 'physical_prototypes'

    id = Column(String(36), primary_key=True, default=lambda: uuid.uuid4().hex)
    project_id = Column(String(32), ForeignKey('projects.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = Column(UUID, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    template = Column(String(80), nullable=False, default='generic')
    status = Column(String(32), nullable=False, default='draft')  # draft|ready|running|error
    manifest = Column(JSONB_SQLITE, nullable=False, default=dict)
    mappings = Column(JSONB_SQLITE, nullable=False, default=list)
    scene = Column(JSONB_SQLITE, nullable=False, default=dict)
    adapter = Column(JSONB_SQLITE, nullable=False, default=dict)
    metadata_ = Column('metadata', JSONB_SQLITE, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    user = relationship('User')
    project = relationship('Project')
    runs = relationship('PrototypeRun', back_populates='prototype', cascade='all, delete-orphan')

    __table_args__ = (
        Index('ix_physical_prototypes_updated_at', 'updated_at'),
    )

class PrototypeRun(Base):
    """A physics/signal-bridge test run for a physical prototype."""
    __tablename__ = 'prototype_runs'

    id = Column(String(36), primary_key=True, default=lambda: uuid.uuid4().hex)
    prototype_id = Column(String(36), ForeignKey('physical_prototypes.id', ondelete='CASCADE'), nullable=False, index=True)
    status = Column(String(32), nullable=False, default='created')  # created|running|passed|failed|error|stopped
    scenario = Column(JSONB_SQLITE, nullable=False, default=dict)
    inputs = Column(JSONB_SQLITE, nullable=False, default=dict)
    observations = Column(JSONB_SQLITE, nullable=False, default=dict)
    assertions = Column(JSONB_SQLITE, nullable=False, default=list)
    logs = Column(JSONB_SQLITE, nullable=False, default=list)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    prototype = relationship('PhysicalPrototype', back_populates='runs')

    __table_args__ = (
        Index('ix_prototype_runs_created_at', 'created_at'),
    )
