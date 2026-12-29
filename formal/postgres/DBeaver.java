import java.nio.file.*;
import java.sql.*;
import java.util.*;

/** Replay DBeaver's captured sessions, inspect the tables through pgJDBC and edit rows. Print one JSON array per line. */
class DBeaver {
    interface Call<T> {
        T run() throws SQLException;
    }

    // Resolve types after the captured statements because the driver looks up unknown types with its own queries.
    private static final Map<String, ResultSetMetaData> TYPES = new LinkedHashMap<>();

    private static String json(Object value) {
        if (value == null) return "null";
        if (value instanceof List<?> list) {
            return "[" + String.join(",", list.stream().map(DBeaver::json).toList()) + "]";
        }
        StringBuilder text = new StringBuilder("\"");
        for (char c : value.toString().toCharArray()) {
            text.append(c < ' ' || c > '~' || c == '"' || c == '\\' ? String.format("\\u%04x", (int) c) : c);
        }
        return text.append('"').toString();
    }

    private static void print(Object... parts) {
        System.out.println(json(Arrays.asList(parts)));
    }

    /** Print a whole result. An SQLSTATE is an observation, so later stages still run. */
    private static List<Map<String, String>> observe(String stage, Call<ResultSet> call) {
        List<Map<String, String>> found = new ArrayList<>();
        List<Object> rows = new ArrayList<>();
        try (ResultSet result = call.run()) {
            ResultSetMetaData fields = result.getMetaData();
            List<String> labels = new ArrayList<>();
            for (int i = 1; i <= fields.getColumnCount(); i++) labels.add(fields.getColumnLabel(i));
            while (result.next()) {
                List<String> row = new ArrayList<>();
                Map<String, String> named = new HashMap<>();
                for (int i = 1; i <= labels.size(); i++) {
                    row.add(result.getString(i));
                    named.put(labels.get(i - 1), row.get(i - 1));
                }
                // DBeaver reads the ACL as an object. The driver then looks up its array type.
                if (stage.equals("namespaces") && rows.isEmpty()) result.getObject("nspacl");
                rows.add(row);
                found.add(named);
            }
            print("rows", stage, labels, rows);
            TYPES.put(stage, fields);
        } catch (SQLException error) {
            print("error", stage, error.getSQLState(), error.getMessage());
        }
        return found;
    }

    private static List<Map<String, String>> query(Connection session, String stage, String sql, Object... values) {
        try (PreparedStatement statement = session.prepareStatement(sql)) {
            for (int i = 0; i < values.length; i++) statement.setObject(i + 1, values[i]);
            return observe(stage, statement::executeQuery);
        } catch (SQLException error) {
            print("error", stage, error.getSQLState(), error.getMessage());
            return List.of();
        }
    }

    private static void edit(Connection session, String sql, Object... values) {
        try (PreparedStatement statement = session.prepareStatement(sql)) {
            for (int i = 0; i < values.length; i++) {
                if (values[i] == null) statement.setNull(i + 1, Types.VARCHAR);
                else statement.setObject(i + 1, values[i]);
            }
            print("edit", sql, String.valueOf(statement.executeUpdate()));
        } catch (SQLException error) {
            print("edit", sql, error.getSQLState());
        }
    }

    /** Bind the identifier that this server returned for a name, as DBeaver does. */
    private static Long oid(List<Map<String, String>> rows, String column, String name) {
        for (var row : rows) {
            if (name.equals(row.get(column))) return Long.valueOf(row.get("oid"));
        }
        return null;
    }

    private static void types() {
        TYPES.forEach((stage, fields) -> {
            List<String> names = new ArrayList<>();
            try {
                for (int i = 1; i <= fields.getColumnCount(); i++) names.add(fields.getColumnTypeName(i));
                print("types", stage, names);
            } catch (SQLException error) {
                print("error", stage + " types", error.getSQLState(), error.getMessage());
            }
        });
        TYPES.clear();
    }

    private static Connection open(String url, String role, String database) throws SQLException {
        Connection session = DriverManager.getConnection(url);
        session.setClientInfo("ApplicationName", "DBeaver 26.2.0 - " + role + " <" + database + ">");
        return session;
    }

    public static void main(String[] args) throws Exception {
        String database = args[1];
        String url = "jdbc:postgresql://127.0.0.1:" + args[0] + "/" + database
                + "?sslmode=disable&user=postgres&connectTimeout=5&socketTimeout=15";
        Map<String, String> sql = new HashMap<>();
        for (String section : Files.readString(Path.of(args[2])).split("(?m)^-- ")) {
            if (!section.isEmpty()) {
                int end = section.indexOf('\n');
                sql.put(section.substring(0, end), section.substring(end + 1, section.length() - 1));
            }
        }
        // DBeaver keeps both sessions open.
        try (Connection main = open(url, "Main", database)) {
            query(main, "search path", sql.get("search path"));
            query(main, "session", sql.get("session"));
            Long schema = oid(query(main, "namespaces", sql.get("namespaces")), "nspname", "public");
            try (Connection metadata = open(url, "Metadata", database)) {
                query(metadata, "metadata search path", sql.get("search path"));
                query(metadata, "metadata session", sql.get("session"));
                query(metadata, "database", sql.get("database"), database);
                query(metadata, "setting", sql.get("setting"), "standard_conforming_strings");
                for (String stage : List.of("keywords", "version", "enum probe", "class probe", "types", "enums")) {
                    query(metadata, stage, sql.get(stage));
                }
                Long table = oid(query(metadata, "relations", sql.get("relations"), schema), "relname", "child");
                query(metadata, "attributes", sql.get("attributes"), table);

                DatabaseMetaData db = metadata.getMetaData();
                print("driver", db.getDriverVersion());
                observe("getSchemas", db::getSchemas);
                observe("getTables", () -> db.getTables(null, "public", "%", new String[] {"TABLE"}));
                observe("getColumns", () -> db.getColumns(null, "public", "%", "%"));
                for (String name : List.of("parent", "child")) {
                    observe("getPrimaryKeys " + name, () -> db.getPrimaryKeys(null, "public", name));
                    observe("getIndexInfo " + name, () -> db.getIndexInfo(null, "public", name, false, false));
                }
                observe("getImportedKeys", () -> db.getImportedKeys(null, "public", "child"));
                observe("getExportedKeys", () -> db.getExportedKeys(null, "public", "parent"));
                types();
            }
            edit(main, "INSERT INTO public.parent (id, label) VALUES(?, ?)", 1, "first");
            edit(main, "INSERT INTO public.parent (id, label) VALUES(?, ?)", 2, "second");
            edit(main, "INSERT INTO public.child (id, pid) VALUES(?, ?)", 10, 1);
            query(main, "inserted default", "SELECT id, pid, note FROM public.child WHERE id=?", 10);
            edit(main, "INSERT INTO public.child (id, pid, note) VALUES(?, ?, ?)", 11, 2, "猫");
            query(main, "inserted text", "SELECT id, pid, note FROM public.child WHERE id=?", 11);
            edit(main, "INSERT INTO public.child (id, pid, note) VALUES(?, ?, ?)", 12, 1, "discard");
            edit(main, "UPDATE public.child SET note=? WHERE id=?", "edited", 10);
            edit(main, "UPDATE public.child SET note=? WHERE id=?", null, 11);
            edit(main, "DELETE FROM public.child WHERE id=?", 12);
            edit(main, "INSERT INTO public.child (id, pid) VALUES(?, ?)", 13, 99);
            edit(main, "DELETE FROM public.parent WHERE id=?", 1);
            types();
        }
        // Require the edits to survive the session that committed them.
        try (Connection fresh = open(url, "Main", database)) {
            query(fresh, "parent rows", "SELECT * FROM public.parent ORDER BY id");
            query(fresh, "child rows", "SELECT * FROM public.child ORDER BY id");
            types();
        }
    }
}
