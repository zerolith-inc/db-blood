import com.beust.jcommander.JCommander;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.sql.DriverManager;
import java.sql.SQLException;
import java.util.List;
import java.util.Properties;
import sqlancer.IgnoreMeException;
import sqlancer.Main;
import sqlancer.MainOptions;
import sqlancer.Randomly;
import sqlancer.SQLConnection;
import sqlancer.common.oracle.TestOracle;
import sqlancer.postgres.PostgresGlobalState;
import sqlancer.postgres.PostgresOptions;
import sqlancer.postgres.PostgresProvider;

public final class SqlancerCheck extends PostgresProvider {
    @Override
    public SQLConnection createDatabase(PostgresGlobalState state) throws SQLException {
        var properties = new Properties();
        properties.setProperty("user", "postgres");
        properties.setProperty("sslmode", "disable");
        properties.setProperty("socketFactory", "org.newsclub.net.unix.AFUNIXSocketFactory$FactoryArg");
        properties.setProperty("socketFactoryArg", Path.of(".s.PGSQL.5432").toAbsolutePath().toString());
        // The socket factory routes every connection to the cluster in this working directory.
        var connection = DriverManager.getConnection("jdbc:postgresql://localhost/postgres", properties);
        try (var statement = connection.createStatement();
             var rows = statement.executeQuery("""
                SELECT current_setting('server_version_num'), current_setting('data_directory'),
                       inet_server_addr() IS NULL
                """)) {
            if (!rows.next() || !"180007".equals(rows.getString(1))
                    || !Path.of("data").toAbsolutePath().toString().equals(rows.getString(2)) || !rows.getBoolean(3)) {
                throw new SQLException("Expected the private PostgreSQL 18.7 cluster");
            }
        }
        return new SQLConnection(connection);
    }

    @Override
    public void generateDatabase(PostgresGlobalState state) throws Exception {
        generateOnlyKnown = true;
        readFunctions(state);
        state.setAllowedFunctionTypes(java.util.Arrays.asList(PostgresGlobalState.IMMUTABLE));
        try (var statement = state.getConnection().createStatement()) {
            statement.execute("CREATE TABLE t0 (c0 integer PRIMARY KEY, c1 boolean, c2 text)");
            statement.execute("INSERT INTO t0 VALUES (-1, false, ''), (0, NULL, NULL), (1, true, 'a'), (2, true, 'a')");
            try (var rows = statement.executeQuery("""
                    SELECT json_agg(t0 ORDER BY c0)::jsonb =
                        '[{"c0":-1,"c1":false,"c2":""},{"c0":0,"c1":null,"c2":null},
                          {"c0":1,"c1":true,"c2":"a"},{"c0":2,"c1":true,"c2":"a"}]'::jsonb FROM t0
                    """)) {
                if (!rows.next() || !rows.getBoolean(1)) {
                    throw new AssertionError("SQLancer initial rows differ");
                }
            }
        }
    }

    @Override
    protected TestOracle getTestOracle(PostgresGlobalState state) throws Exception {
        var oracle = super.getTestOracle(state);
        var log = Path.of("logs/postgres/postgres-cur.log");
        // SQLancer flushes each emitted SELECT before executing it. Preserve the inputs
        // for ignored attempts separately, including attempts that emitted no SQL.
        return () -> {
            int start = Files.readString(log).length();
            try {
                oracle.check();
            } catch (IgnoreMeException ignored) {
                Files.writeString(Path.of("skipped.sql"), "-- skipped\n" + Files.readString(log).substring(start),
                        StandardOpenOption.CREATE, StandardOpenOption.APPEND);
                throw ignored;
            }
        };
    }

    public static void main(String[] args) throws Exception {
        var options = new MainOptions();
        JCommander.newBuilder().addObject(options).build().parse(
                "--num-queries", "64", "--max-expression-depth", "2", "--log-execution-time", "false");
        Randomly.initialize(options);
        var postgres = new PostgresOptions();
        postgres.testCollations = false;
        postgres.oracle = List.of(PostgresOptions.PostgresOracleFactory.NOREC);
        // Run synchronously so that oracle failures propagate to the process exit code.
        new Main.DBMSExecutor<>(new SqlancerCheck(), options, postgres, "postgres", new Randomly(42)).run();
        long checked = Main.nrQueries.get();
        if (Main.nrDatabases.get() != 1 || checked != 32) {
            throw new AssertionError("Expected 32 completed NoREC comparisons, got " + checked);
        }
    }
}
