"""Use Django's migration operations and the PostgreSQL backend."""
import os

import django
from django.conf import settings
import psycopg

settings.configure(DATABASES={"default": {
    "ENGINE": "django.db.backends.postgresql", "NAME": os.environ["PGDATABASE"],
    "USER": "postgres", "HOST": os.environ["PGHOST"],
}}, INSTALLED_APPS=[])
django.setup()

from django.db import connection, IntegrityError, migrations, models, transaction
from django.db.migrations.state import ProjectState

print(f"Django {django.get_version()}, Psycopg {psycopg.__version__}")


def migrate():
    migration = migrations.Migration("initial", "library")
    migration.operations = [
        migrations.CreateModel("Author", [
            ("id", models.IntegerField(primary_key=True)), ("name", models.TextField(unique=True)),
        ], options={"db_table": "authors"}),
        migrations.CreateModel("Book", [
            ("id", models.IntegerField(primary_key=True)),
            ("author", models.ForeignKey("library.Author", on_delete=models.CASCADE)),
        ], options={"db_table": "books"}),
        migrations.AddField("book", "note", models.TextField(null=True)),
    ]
    with connection.schema_editor() as editor:
        state = migration.apply(ProjectState(), editor)
    return state


if __name__ == "__main__":
    state = migrate()
    Author = state.apps.get_model("library", "Author")
    Book = state.apps.get_model("library", "Book")
    with connection.cursor() as cur:
        constraints = connection.introspection.get_constraints(cur, "books")
        if not any(c["foreign_key"] == ("authors", "id") for c in constraints.values()):
            raise AssertionError("missing reflected foreign key")


    def read(note):
        book = Book.objects.select_related("author").get()
        if (book.id, book.author.id, book.author.name, book.note) != (10, 1, "ivy", note):
            raise AssertionError("unexpected joined row")
        return book


    with transaction.atomic():
        author = Author.objects.create(id=1, name="ivy")
        Book.objects.create(id=10, author=author, note=None)
    book = read(None)
    book.note = "O'Brien 日本"
    book.save(update_fields=["note"])
    try:
        with transaction.atomic():
            read("O'Brien 日本")
            Book.objects.filter(id=10).update(note="undo")
            read("undo")
            Author.objects.create(id=2, name="ivy")
    except IntegrityError as error:
        if error.__cause__.sqlstate != "23505":
            raise
    else:
        raise AssertionError("expected unique violation")
    connection.close()
    with transaction.atomic():
        book = read("O'Brien 日本")
        book.delete()
        book.author.delete()
    connection.close()
