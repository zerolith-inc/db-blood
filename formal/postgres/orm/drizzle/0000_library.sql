CREATE TABLE "authors" ("id" integer PRIMARY KEY, "name" text NOT NULL UNIQUE);
--> statement-breakpoint
CREATE TABLE "books" ("id" integer PRIMARY KEY, "author_id" integer NOT NULL REFERENCES "authors"("id"));
--> statement-breakpoint
ALTER TABLE "books" ADD COLUMN "note" text;
