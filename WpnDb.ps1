# Minimal read-only SQLite access via Windows' built-in winsqlite3.dll (no installs needed).
if (-not ([System.Management.Automation.PSTypeName]'WinSqlite').Type) {
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class WinSqlite {
    const string Dll = "winsqlite3.dll";
    [DllImport(Dll, CallingConvention = CallingConvention.StdCall)] static extern int sqlite3_open_v2(byte[] file, out IntPtr db, int flags, IntPtr vfs);
    [DllImport(Dll, CallingConvention = CallingConvention.StdCall)] static extern int sqlite3_close(IntPtr db);
    [DllImport(Dll, CallingConvention = CallingConvention.StdCall)] static extern int sqlite3_prepare_v2(IntPtr db, byte[] sql, int n, out IntPtr stmt, IntPtr tail);
    [DllImport(Dll, CallingConvention = CallingConvention.StdCall)] static extern int sqlite3_step(IntPtr stmt);
    [DllImport(Dll, CallingConvention = CallingConvention.StdCall)] static extern int sqlite3_finalize(IntPtr stmt);
    [DllImport(Dll, CallingConvention = CallingConvention.StdCall)] static extern int sqlite3_column_count(IntPtr stmt);
    [DllImport(Dll, CallingConvention = CallingConvention.StdCall)] static extern int sqlite3_column_type(IntPtr stmt, int i);
    [DllImport(Dll, CallingConvention = CallingConvention.StdCall)] static extern IntPtr sqlite3_column_name(IntPtr stmt, int i);
    [DllImport(Dll, CallingConvention = CallingConvention.StdCall)] static extern long sqlite3_column_int64(IntPtr stmt, int i);
    [DllImport(Dll, CallingConvention = CallingConvention.StdCall)] static extern IntPtr sqlite3_column_blob(IntPtr stmt, int i);
    [DllImport(Dll, CallingConvention = CallingConvention.StdCall)] static extern int sqlite3_column_bytes(IntPtr stmt, int i);
    [DllImport(Dll, CallingConvention = CallingConvention.StdCall)] static extern IntPtr sqlite3_errmsg(IntPtr db);

    static string Utf8(IntPtr p) {
        if (p == IntPtr.Zero) return null;
        int len = 0; while (Marshal.ReadByte(p, len) != 0) len++;
        byte[] b = new byte[len]; Marshal.Copy(p, b, 0, len);
        return Encoding.UTF8.GetString(b);
    }
    static byte[] Z(string s) { return Encoding.UTF8.GetBytes(s + "\0"); }

    // Returns rows as dictionaries; BLOB/TEXT columns are decoded as UTF-8 strings.
    public static List<Dictionary<string, object>> Query(string path, string sql) {
        IntPtr db;
        // SQLITE_OPEN_READONLY (1) | SQLITE_OPEN_URI (0x40)
        int rc = sqlite3_open_v2(Z(path), out db, 0x1, IntPtr.Zero);
        if (rc != 0) throw new Exception("open failed: " + rc);
        try {
            IntPtr st;
            rc = sqlite3_prepare_v2(db, Z(sql), -1, out st, IntPtr.Zero);
            if (rc != 0) throw new Exception("prepare failed: " + Utf8(sqlite3_errmsg(db)));
            var rows = new List<Dictionary<string, object>>();
            try {
                int n = sqlite3_column_count(st);
                while (true) {
                    rc = sqlite3_step(st);
                    if (rc == 101) break;            // SQLITE_DONE
                    if (rc != 100) throw new Exception("step failed: " + Utf8(sqlite3_errmsg(db)));
                    var row = new Dictionary<string, object>();
                    for (int i = 0; i < n; i++) {
                        string name = Utf8(sqlite3_column_name(st, i));
                        int t = sqlite3_column_type(st, i);
                        if (t == 1) row[name] = sqlite3_column_int64(st, i);
                        else if (t == 5) row[name] = null;
                        else {
                            int len = sqlite3_column_bytes(st, i);
                            IntPtr p = sqlite3_column_blob(st, i);
                            byte[] b = new byte[len];
                            if (len > 0) Marshal.Copy(p, b, 0, len);
                            row[name] = Encoding.UTF8.GetString(b);
                        }
                    }
                    rows.Add(row);
                }
            } finally { sqlite3_finalize(st); }
            return rows;
        } finally { sqlite3_close(db); }
    }
}
'@
}

$script:WpnDbPath = Join-Path $env:LOCALAPPDATA 'Microsoft\Windows\Notifications\wpndatabase.db'
