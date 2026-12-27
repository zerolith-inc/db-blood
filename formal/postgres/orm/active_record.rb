require "active_record"
require "pg"

puts "Active Record #{ActiveRecord::VERSION::STRING}, pg #{PG::VERSION}"
ActiveRecord::Base.establish_connection(
  adapter: "postgresql", host: ENV.fetch("ZDB_REFERENCE_SOCKET"),
  database: ENV.fetch("PGDATABASE"), username: "postgres"
)

class Library < ActiveRecord::Migration[7.2]
  def change
    create_table :authors, id: :integer do |t|
      t.text :name, null: false, index: { unique: true }
    end
    create_table :books, id: :integer do |t|
      t.references :author, type: :integer, null: false, foreign_key: true
    end
    add_column :books, :note, :text
  end
end

class Author < ActiveRecord::Base
end

class Book < ActiveRecord::Base
  belongs_to :author
end

def read_book(note)
  book = Book.eager_load(:author).sole
  raise "unexpected joined row" unless [book.id, book.author.id, book.author.name, book.note] == [10, 1, "ivy", note]
  book
end

ActiveRecord::Migration.verbose = false
Library.migrate(:up)
raise "missing foreign key" unless Book.connection.foreign_key_exists?(:books, :authors)
Book.transaction do
  author = Author.create!(id: 1, name: "ivy")
  Book.create!(id: 10, author: author, note: nil)
end
read_book(nil).update!(note: "O'Brien 日本")
begin
  Book.transaction do
    read_book("O'Brien 日本").update!(note: "undo")
    read_book("undo")
    Author.create!(id: 2, name: "ivy")
  end
  raise "expected unique violation"
rescue ActiveRecord::RecordNotUnique => error
  raise unless error.cause.result.error_field(PG::Result::PG_DIAG_SQLSTATE) == "23505"
end
Book.connection_pool.disconnect!
Book.transaction do
  book = read_book("O'Brien 日本")
  book.destroy!
  book.author.destroy!
end
Book.connection_pool.disconnect!
