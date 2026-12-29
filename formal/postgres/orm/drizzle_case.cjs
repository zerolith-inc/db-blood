const assert = require("node:assert/strict")
const { Pool } = require("pg")
const { eq } = require("drizzle-orm")
const { pgTable, integer, text } = require("drizzle-orm/pg-core")
const { drizzle } = require("drizzle-orm/node-postgres")
const { migrate } = require("drizzle-orm/node-postgres/migrator")

const authors = pgTable("authors", {
  id: integer().primaryKey(), name: text().notNull().unique(),
})
const books = pgTable("books", {
  id: integer().primaryKey(), authorId: integer("author_id").notNull().references(() => authors.id),
  note: text(),
})

async function connected(work) {
  const pool = new Pool({
    host: process.env.PGHOST, database: process.env.PGDATABASE,
    port: Number(process.env.PGPORT), user: "postgres", max: 1,
  })
  try {
    await work(drizzle(pool))
  } finally {
    await pool.end()
  }
}

async function read(db, note) {
  const result = await db.select().from(books).innerJoin(authors, eq(books.authorId, authors.id))
  assert.deepEqual(result, [
    { books: { id: 10, authorId: 1, note }, authors: { id: 1, name: "ivy" } },
  ])
}

async function run() {
  await connected(async db => {
    await migrate(db, { migrationsFolder: "./drizzle" })
    await db.transaction(async tx => {
      await tx.insert(authors).values({ id: 1, name: "ivy" })
      await tx.insert(books).values({ id: 10, authorId: 1, note: null })
    })
    await read(db, null)
    await db.update(books).set({ note: "O'Brien 日本" }).where(eq(books.id, 10))
    await read(db, "O'Brien 日本")
    await assert.rejects(db.transaction(async tx => {
      await tx.update(books).set({ note: "undo" }).where(eq(books.id, 10))
      await read(tx, "undo")
      await tx.insert(authors).values({ id: 2, name: "ivy" })
    }), error => error.cause?.code === "23505")
  })
  await connected(async db => {
    await read(db, "O'Brien 日本")
    await db.transaction(async tx => {
      await tx.delete(books).where(eq(books.id, 10))
      await tx.delete(authors).where(eq(authors.id, 1))
    })
  })
}

run().catch(error => { console.error(error); process.exitCode = 1 })
