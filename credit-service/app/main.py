from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from fastapi.responses import JSONResponse

from .auth import CurrentUser, current_user, load_jwt_public_key
from .database import create_database_engine
from .schema import metadata
from .api_schemas import (
    CreditBalanceResponse,
    LedgerPageResponse,
)

from .credit_queries import (
    UserError,
    get_account,
    list_ledger,
    ensure_account,
)

def create_app() -> FastAPI:
    engine = create_database_engine()
    public_key = load_jwt_public_key()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            metadata.create_all(engine)
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            app.state.database = engine
            app.state.jwt_public_key = public_key
            yield
        finally:
            engine.dispose()

    app = FastAPI(
        title="CampusRun Credit Service",
        version="1.0.0",
        lifespan=lifespan,
    )

    @app.exception_handler(IntegrityError)
    async def integrity_error(request, error):
        return JSONResponse(status_code=409, content={"detail": "Conflicting credit operation or balance constraint."})

    @app.exception_handler(UserError)
    async def missing_account(request, error):
        return JSONResponse(status_code=404, content={"detail": str(error)})

    @app.get("/health")
    def health(request: Request) -> dict[str, str]:
        try:
            with request.app.state.database.connect() as connection:
                connection.execute(text("SELECT 1"))
        except OperationalError:
            raise HTTPException(503, "Database unavailable.") from None
        return {"status": "ok"}

    @app.get("/api/v1/credits/me", response_model=CreditBalanceResponse)
    def get_credits(request: Request,
                    caller: CurrentUser = Depends(current_user)):
        with request.app.state.database.connect() as connection:
            try:
                return get_account(connection, caller.id)
            except UserError as error:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Credit account has not been initialized.",
                ) from error

    @app.post("/api/v1/credits/me/initialize", response_model=CreditBalanceResponse)
    def initialize_credits(
        request: Request,
        caller: CurrentUser = Depends(current_user),
    ):
        with request.app.state.database.begin() as connection:
            return ensure_account(connection, caller.id)

    @app.get("/api/v1/credits/me/ledger", response_model=LedgerPageResponse)
    def read_my_ledger(
        request: Request,
        page: int = Query(1, ge=1),
        page_size: int = Query(20, ge=1, le=100),
        caller: CurrentUser = Depends(current_user),
    ):
        """The caller's credit ledger entries, newest first."""
        with request.app.state.database.connect() as connection:
            try:
                return list_ledger(connection, caller.id, page=page, page_size=page_size)
            except UserError as error:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Credit account has not been initialized.",
                ) from error

    return app
