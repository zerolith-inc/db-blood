import org.postgresql.ds.PGSimpleDataSource;
import org.postgresql.jdbc.PgConnection;

public final class JdbcStartup {
    public static void main(String[] args) throws Exception {
        var source = new PGSimpleDataSource();
        source.setServerNames(new String[] {"127.0.0.1"});
        source.setPortNumbers(new int[] {Integer.parseInt(args[0])});
        source.setUser("postgres");
        source.setDatabaseName("main");
        source.setSslMode("disable");
        source.setConnectTimeout(5);
        source.setSocketTimeout(5);
        // Leave query mode and application name at the driver's defaults.
        try (var connection = source.getConnection()) {
            var session = connection.unwrap(PgConnection.class);
            System.out.println(connection.getMetaData().getDriverVersion());
            for (String key : new String[] {"server_version", "client_encoding", "DateStyle",
                    "TimeZone", "application_name"}) {
                System.out.println(key + "=" + session.getParameterStatus(key));
            }
            System.out.println(session.getTransactionState());
        }
    }
}
