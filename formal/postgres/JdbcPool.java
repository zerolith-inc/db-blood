import java.nio.file.Path;
import java.sql.PreparedStatement;
import java.sql.SQLException;
import java.sql.Types;
import java.util.HexFormat;
import org.postgresql.PGResultSetMetaData;
import org.postgresql.ds.PGConnectionPoolDataSource;
import org.postgresql.jdbc.PgConnection;
import org.postgresql.jdbc.PreferQueryMode;

public final class JdbcPool {
    static final String INSERT = "INSERT INTO jdbc_pool VALUES (?, ?)";

    static void insert(PgConnection session, PreparedStatement statement, long key, byte[] value)
            throws SQLException {
        statement.setLong(1, key);
        if (value == null) {
            statement.setNull(2, Types.BINARY);
        } else {
            statement.setBytes(2, value);
        }
        String result;
        try {
            result = "count " + statement.executeUpdate();
        } catch (SQLException error) {
            result = "error " + error.getSQLState();
        }
        System.out.println("insert " + key + " " + result + " " + session.getTransactionState());
    }

    public static void main(String[] args) throws Exception {
        var source = new PGConnectionPoolDataSource();
        source.setUser("postgres");
        source.setDatabaseName(args[2]);
        source.setPortNumbers(new int[] {Integer.parseInt(args[1])});
        if (Path.of(args[0]).isAbsolute()) {
            source.setSocketFactory("org.newsclub.net.unix.AFUNIXSocketFactory$FactoryArg");
            source.setSocketFactoryArg(Path.of(args[0], ".s.PGSQL." + args[1]).toString());
        } else if (args[0].equals("127.0.0.1")) {
            source.setServerNames(new String[] {args[0]});
        } else {
            throw new IllegalArgumentException("expected a private socket directory or loopback");
        }
        source.setSslMode("disable");
        source.setPrepareThreshold(-1);
        source.setPreferQueryMode(PreferQueryMode.EXTENDED);
        source.setConnectTimeout(5);
        source.setSocketTimeout(5);

        var pooled = source.getPooledConnection();
        try {
            PgConnection session;
            try (var first = pooled.getConnection(); var ddl = first.createStatement()) {
                session = first.unwrap(PgConnection.class);
                System.out.println("pgJDBC " + first.getMetaData().getDriverVersion());
                ddl.executeUpdate("CREATE TEMP TABLE jdbc_pool (id bigint PRIMARY KEY, payload bytea)");
                try (var write = first.prepareStatement(INSERT)) {
                    insert(session, write, 1, new byte[] {0, -1});
                    insert(session, write, 2, null);
                    insert(session, write, 3, new byte[0]);
                    first.setAutoCommit(false);
                    insert(session, write, 4, new byte[] {42});
                    try (var lookup = first.prepareStatement(
                            "SELECT id, payload FROM jdbc_pool WHERE id = ?")) {
                        lookup.setLong(1, 4);
                        try (var rows = lookup.executeQuery()) {
                            while (rows.next()) {
                                long key = rows.getLong(1);
                                byte[] value = rows.getBytes(2);
                                System.out.println("pending " + key + " " + (rows.wasNull() ? "NULL"
                                        : "0x" + HexFormat.of().formatHex(value)));
                            }
                        }
                    }
                    insert(session, write, 1, null);
                    insert(session, write, 5, null);
                    first.rollback();
                    System.out.println("rollback " + session.getTransactionState());
                }
            }
            try (var next = pooled.getConnection(); var read = next.prepareStatement(
                    "SELECT id, payload FROM jdbc_pool WHERE id >= ? ORDER BY id")) {
                System.out.println("reused " + (session == next.unwrap(PgConnection.class))
                        + " autocommit " + next.getAutoCommit());
                read.setLong(1, 1);
                try (var rows = read.executeQuery()) {
                    var meta = rows.getMetaData();
                    var pg = meta.unwrap(PGResultSetMetaData.class);
                    for (int i = 1; i <= meta.getColumnCount(); i++) {
                        System.out.println(meta.getColumnLabel(i) + " " + meta.getColumnTypeName(i)
                                + " format " + pg.getFormat(i));
                    }
                    while (rows.next()) {
                        long key = rows.getLong(1);
                        byte[] value = rows.getBytes(2);
                        System.out.println("row " + key + " " + (rows.wasNull() ? "NULL"
                                : "0x" + HexFormat.of().formatHex(value)));
                    }
                }
                System.out.println("read " + session.getTransactionState());
            }
        } finally {
            pooled.close();
        }
    }
}
