use sqlx::postgres::{PgConnectOptions, PgPoolOptions, PgSslMode};
use sqlx::{Column, Connection, PgConnection, Row, TypeInfo};
use std::time::Duration;

async fn insert(conn: &mut PgConnection, key: i64, value: Option<&[u8]>) -> sqlx::Result<()> {
    let result = sqlx::query("INSERT INTO sqlx_pool VALUES ($1, $2)")
        .bind(key)
        .bind(value)
        .execute(conn)
        .await;
    match result {
        Ok(done) => println!("insert {key} count {}", done.rows_affected()),
        Err(sqlx::Error::Database(error)) => {
            println!("insert {key} error {}", error.code().unwrap())
        }
        Err(error) => return Err(error),
    }
    Ok(())
}

async fn read(conn: &mut PgConnection, stage: &str) -> sqlx::Result<()> {
    println!("{stage} in_transaction={}", conn.is_in_transaction());
    let rows = sqlx::query("SELECT id, payload FROM sqlx_pool ORDER BY id")
        .fetch_all(conn)
        .await?;
    for row in rows {
        for col in row.columns() {
            let raw = row.try_get_raw(col.ordinal())?;
            print!(
                "{} {} {:?} ",
                col.name(),
                col.type_info().name(),
                raw.format()
            );
        }
        let id: i64 = row.try_get("id")?;
        let value: Option<Vec<u8>> = row.try_get("payload")?;
        println!("{id} {value:?}");
    }
    Ok(())
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> sqlx::Result<()> {
    let options = PgConnectOptions::new().ssl_mode(PgSslMode::Disable);
    assert_eq!(options.get_host(), "127.0.0.1");
    let pool = PgPoolOptions::new()
        .max_connections(1)
        .acquire_timeout(Duration::from_secs(5))
        // A replacement on checkout would add a connection event to the transcript.
        .after_connect(|conn, _| {
            Box::pin(async move {
                println!("connected {}", conn.server_version_num().unwrap());
                Ok(())
            })
        })
        .connect_with(options)
        .await?;

    let mut first = pool.acquire().await?;
    sqlx::query("CREATE TABLE sqlx_pool (id bigint PRIMARY KEY, payload bytea)")
        .execute(&mut *first)
        .await?;
    let mut committed = first.begin().await?;
    insert(&mut committed, 2, None).await?;
    insert(&mut committed, -4_294_967_297, Some(&[0, 255])).await?;
    insert(&mut committed, 3, Some(&[])).await?;
    committed.commit().await?;

    let mut pending = first.begin().await?;
    insert(&mut pending, 4, Some(&[42])).await?;
    read(&mut pending, "pending").await?;
    insert(&mut pending, 2, Some(&[99])).await?;
    insert(&mut pending, 5, None).await?;
    pending.rollback().await?;
    drop(first);

    let mut reused = pool.acquire().await?;
    read(&mut reused, "reused").await?;
    reused.close().await?;
    let mut fresh = pool.acquire().await?;
    read(&mut fresh, "reconnected").await?;
    fresh.close().await?;
    pool.close().await;
    Ok(())
}
