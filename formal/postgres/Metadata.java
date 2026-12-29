import java.sql.*;
import java.util.*;

class Metadata {
    private static void query(String name, ResultSet result, String... fields) throws SQLException {
        List<String> rows = new ArrayList<>();
        try (result) {
            while (result.next()) {
                List<String> row = new ArrayList<>();
                for (String field : fields) {
                    row.add(result.getString(field));
                }
                rows.add(row.toString());
            }
        }
        Collections.sort(rows);
        System.out.println(name + " " + rows);
    }

    public static void main(String[] args) throws SQLException {
        String url = "jdbc:postgresql://127.0.0.1:" + args[0]
                + "/main?sslmode=disable&user=postgres&socketTimeout=10";
        try (Connection connection = DriverManager.getConnection(url)) {
            DatabaseMetaData db = connection.getMetaData();
            query("schemas", db.getSchemas(), "TABLE_SCHEM", "TABLE_CATALOG");
            query("catalogs", db.getCatalogs(), "TABLE_CAT");
            query("tables", db.getTables(null, "public", "%", new String[]{"TABLE"}),
                    "TABLE_NAME", "TABLE_TYPE");
            query("columns", db.getColumns(null, "public", "child", "%"),
                    "COLUMN_NAME", "TYPE_NAME", "NULLABLE", "ORDINAL_POSITION");
            query("PK", db.getPrimaryKeys(null, "public", "child"), "COLUMN_NAME", "PK_NAME", "KEY_SEQ");
            query("index", db.getIndexInfo(null, "public", "child", false, false),
                    "COLUMN_NAME", "INDEX_NAME", "ASC_OR_DESC", "NON_UNIQUE");
            String[] names = {"PKTABLE_NAME", "FKTABLE_NAME", "FK_NAME", "PKCOLUMN_NAME", "FKCOLUMN_NAME",
                              "KEY_SEQ", "PK_NAME", "UPDATE_RULE", "DELETE_RULE", "DEFERRABILITY"};
            query("imported", db.getImportedKeys(null, "public", "child"), names);
            query("exported", db.getExportedKeys(null, "public", "parent"), names);
        }
    }
}
