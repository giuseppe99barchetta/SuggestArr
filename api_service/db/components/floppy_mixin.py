"""Database access for Floppy account links (one access token per media user)."""
from typing import Any, Dict, List, Optional


class FloppyMixin:
    _FLOPPY_LINK_COLUMNS = (
        "id, media_user_identity_id, access_token, status, "
        "last_synced_at, last_error, created_at, updated_at, floppy_url"
    )

    @staticmethod
    def _row_to_floppy_link(row) -> Dict[str, Any]:
        status = row[3] or "connected"
        return {
            "id": row[0], "media_user_identity_id": row[1], "access_token": row[2],
            "status": status, "last_synced_at": row[4],
            "last_error": row[5], "created_at": row[6], "updated_at": row[7],
            "floppy_url": row[8],
            "connected": status == "connected",
        }

    def upsert_floppy_account_link(
        self, media_user_identity_id: int, access_token: str, floppy_url: str,
    ) -> None:
        """Create or replace a link bound to the server it was verified against."""
        ph = self._ph()
        insert = (
            f"INSERT INTO floppy_account_links (media_user_identity_id, access_token, "
            f"floppy_url, status, updated_at) VALUES ({ph}, {ph}, {ph}, 'connected', CURRENT_TIMESTAMP)"
        )
        if self.db_type == 'mysql' or self.db_type == 'mariadb':
            conflict = (
                " ON DUPLICATE KEY UPDATE access_token = VALUES(access_token), floppy_url = VALUES(floppy_url)"
            )
        else:
            conflict = (
                " ON CONFLICT (media_user_identity_id) DO UPDATE SET access_token = excluded.access_token, "
                "floppy_url = excluded.floppy_url"
            )
        conflict += ", status = 'connected', last_error = NULL, updated_at = CURRENT_TIMESTAMP"
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(insert + conflict, (media_user_identity_id, access_token, floppy_url))
            conn.commit()

    def get_floppy_account_link(self, media_user_identity_id: int) -> Optional[Dict[str, Any]]:
        ph = self._ph()
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT {self._FLOPPY_LINK_COLUMNS} FROM floppy_account_links "
                f"WHERE media_user_identity_id = {ph}", (media_user_identity_id,),
            )
            row = cursor.fetchone()
        return self._row_to_floppy_link(row) if row else None

    def mark_floppy_account_link(
        self, media_user_identity_id: int, status: str,
        last_error: Optional[str], synced: bool = False,
    ) -> bool:
        """Record the outcome of a job read; ``synced`` also stamps last_synced_at."""
        ph = self._ph()
        query = (
            f"UPDATE floppy_account_links SET status = {ph}, last_error = {ph}, "
            + ("last_synced_at = CURRENT_TIMESTAMP, " if synced else "")
            + f"updated_at = CURRENT_TIMESTAMP WHERE media_user_identity_id = {ph}"
        )
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, (status, last_error, media_user_identity_id))
            updated = cursor.rowcount
            conn.commit()
        return updated > 0

    def unlink_floppy_account(self, media_user_identity_id: int) -> bool:
        ph = self._ph()
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"DELETE FROM floppy_account_links WHERE media_user_identity_id = {ph}",
                (media_user_identity_id,),
            )
            deleted = cursor.rowcount
            conn.commit()
        return deleted > 0

    def get_all_floppy_account_link_statuses(self) -> List[Dict[str, Any]]:
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"SELECT {self._FLOPPY_LINK_COLUMNS} FROM floppy_account_links")
            rows = cursor.fetchall()
        return [self._row_to_floppy_link(r) for r in rows]
