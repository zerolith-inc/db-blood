const assert = require("node:assert/strict")
const { PrismaPg } = require("@prisma/adapter-pg")
const { PrismaClient } = require("./generated")

function open() {
  const adapter = new PrismaPg({
    host: process.env.PGHOST, database: process.env.PGDATABASE,
    port: Number(process.env.PGPORT), user: "postgres", max: 1,
  })
  return new PrismaClient({ adapter })
}

async function read(db, note) {
  assert.deepEqual(await db.book.findMany({ include: { author: true } }), [
    { id: 10, authorId: 1, author: { id: 1, name: "ivy" }, note },
  ])
}

async function run() {
  let db = open()
  try {
    await db.author.create({ data: {
      id: 1, name: "ivy", books: { create: { id: 10, note: null } },
    } })
    await read(db, null)
    await db.book.update({ where: { id: 10 }, data: { note: "O'Brien 日本" } })
    await read(db, "O'Brien 日本")
    await assert.rejects(db.$transaction(async (tx) => {
      await tx.book.update({ where: { id: 10 }, data: { note: "undo" } })
      await read(tx, "undo")
      await tx.author.create({ data: { id: 2, name: "ivy" } })
    }), { code: "P2002" })
  } finally {
    await db.$disconnect()
  }
  db = open()
  try {
    await read(db, "O'Brien 日本")
    await db.$transaction([
      db.book.delete({ where: { id: 10 } }),
      db.author.delete({ where: { id: 1 } }),
    ])
  } finally {
    await db.$disconnect()
  }
}

run().catch(error => { console.error(error); process.exitCode = 1 })
