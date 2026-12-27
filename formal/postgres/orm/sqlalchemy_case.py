"""Run an Alembic migration and SQLAlchemy ORM operations on the reference socket."""
import os

import alembic
from alembic.migration import MigrationContext
from alembic.operations import Operations
import psycopg
import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Session, relationship, joinedload

print(f"SQLAlchemy {sa.__version__}, Alembic {alembic.__version__}, Psycopg {psycopg.__version__}")
engine = sa.create_engine("postgresql+psycopg://", connect_args={
    "host": os.environ["ZDB_REFERENCE_SOCKET"], "dbname": os.environ["PGDATABASE"],
})
with engine.begin() as conn:
    op = Operations(MigrationContext.configure(conn))
    op.create_table("authors", sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
                    sa.Column("name", sa.Text, nullable=False, unique=True))
    op.create_table("books", sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
                    sa.Column("author_id", sa.Integer, sa.ForeignKey("authors.id"), nullable=False))
    op.add_column("books", sa.Column("note", sa.Text))
    inspect = sa.inspect(conn)
    if (inspect.get_foreign_keys("books")[0]["referred_table"] != "authors"
            or inspect.get_unique_constraints("authors")[0]["column_names"] != ["name"]
            or not inspect.get_columns("books")[-1]["nullable"]):
        raise AssertionError("unexpected reflected schema")


class Base(DeclarativeBase):
    pass


class Author(Base):
    __tablename__ = "authors"
    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.Text, nullable=False, unique=True)


class Book(Base):
    __tablename__ = "books"
    id = sa.Column(sa.Integer, primary_key=True)
    author_id = sa.Column(sa.Integer, sa.ForeignKey("authors.id"))
    author = relationship(Author)
    note = sa.Column(sa.Text)


def read(session, note):
    book = session.scalars(sa.select(Book).options(joinedload(Book.author))).one()
    if (book.id, book.author.id, book.author.name, book.note) != (10, 1, "ivy", note):
        raise AssertionError("unexpected joined row")
    return book


with Session(engine) as session, session.begin():
    session.add(Book(id=10, author=Author(id=1, name="ivy"), note=None))
with Session(engine) as session, session.begin():
    read(session, None).note = "O'Brien 日本"
try:
    with Session(engine) as session, session.begin():
        read(session, "O'Brien 日本").note = "undo"
        session.flush()
        session.expire_all()
        read(session, "undo")
        session.add(Author(id=2, name="ivy"))
except sa.exc.IntegrityError as error:
    if error.orig.sqlstate != "23505":
        raise
else:
    raise AssertionError("expected unique violation")
engine.dispose()
with Session(engine) as session, session.begin():
    book = read(session, "O'Brien 日本")
    session.delete(book)
    session.delete(book.author)
engine.dispose()
