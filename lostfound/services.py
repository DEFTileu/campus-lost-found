"""Service container built once in lostfound.app.create_app and stored on app.state.services."""

from dataclasses import dataclass

from psycopg_pool import AsyncConnectionPool

from .config import Community, Settings
from .contracts import IntakeService, LLMClient, PhotoStore, TicketService


@dataclass
class Services:
    pool: AsyncConnectionPool
    settings: Settings
    community: Community
    llm: LLMClient
    photos: PhotoStore
    tickets: TicketService
    intake: IntakeService
