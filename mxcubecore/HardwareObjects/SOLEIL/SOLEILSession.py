import importlib
import logging
import os
import sys
import time

import Session

from mxcubecore import HardwareRepository as HWR


class SOLEILSession(Session.Session):
    def __init__(self, *args, **kwargs):
        Session.Session.__init__(self, *args, **kwargs)
        self.username = ""
        self.gid = ""
        self.uid = ""
        self.projuser = ""
        # YAML 'objects:' role placeholder (HardwareRepository role/attr convention)
        # for the LDAP authenticator wired under this Session.
        self.ldap_authenticator = None
        # Resolved in init() — the SOLEILLdapLogin HO used by authenticate() /
        # set_user_info(). May remain None when no LDAP role is wired (degrades
        # to a non-LDAP auth path; see authenticate()).
        self.ldap_ho = None

    def init(self):
        Session.Session.init(self)
        self.ldap_ho = self.get_object_by_role("ldap_authenticator")

    def authenticate(self, login_id, password):
        """Validate user credentials against LDAP.

        With the ``proposal_db_path`` property set, the proposal must also be
        enabled in the SOLEIL proposal database (Proposal_db_client there).

        Returns:
            (ok: bool, msg: str | None). When no LDAP HO is wired this returns
            (True, None) — sites that do not run LDAP rely on ISPyB for auth.
        """
        # NO_ISPYB dev bypass: accept any credentials without contacting LDAP so
        # the UI can be developed while ISPyB/LDAP are unreachable (see
        # SOLEILISPyBLims).
        if os.environ.get("NO_ISPYB"):
            logging.getLogger("HWR").warning(
                "NO_ISPYB set: skipping LDAP authentication for %s" % login_id
            )
            return True, None
        if self.ldap_ho is not None:
            ok, msg = self.ldap_ho.login(login_id, password)
            if not ok:
                return ok, msg
        proposal_db_path = self.get_property("proposal_db_path")
        if proposal_db_path:
            if proposal_db_path not in sys.path:
                sys.path.append(proposal_db_path)
            proposal_db = importlib.import_module("Proposal_db_client")
            if not proposal_db.is_proposal_enabled(login_id):
                return False, "Proposal %s is not enabled" % login_id
        return True, None

    def path_to_ispyb(self, path):
        ispyb_base = self["file_info"].get_property("ispyb_base_directory") % {
            "projuser": self.projuser
        }
        path = path.replace(
            self["file_info"].get_property("base_directory"), ispyb_base
        )
        return path

    def set_user_info(self, username, user_id=None, group_id=None, projuser=None):
        # user_id/group_id are optional (match sister repo): the login caller passes
        # only username (+ projuser). Derive uid/gid from LDAP if a server is wired.
        # NO_ISPYB dev bypass: skip the LDAP lookup (avoids a slow off-LAN timeout).
        if (
            username
            and not user_id
            and not group_id
            and getattr(self, "ldap_ho", None)
            and not os.environ.get("NO_ISPYB")
        ):
            try:
                user_id, group_id = self.ldap_ho.get_uid_gid(projuser)
            except Exception:
                logging.getLogger("HWR").exception(
                    "SOLEILSession.set_user_info: could not get uid/gid from LDAP"
                )

        user_id = user_id[0] if isinstance(user_id, list) else user_id
        group_id = group_id[0] if isinstance(group_id, list) else group_id

        logging.debug(
            "SESSION - User %s logged in. gid=%s / uid=%s "
            % (username, group_id, user_id)
        )
        self.username = username
        self.group_id = group_id
        self.user_id = user_id
        self.projuser = projuser

    def get_proposal_number(self):
        """
        :returns: The proposal, 'local-user' if no proposal is
                  available
        :rtype: str
        """

        if self.proposal_number:
            return "%s" % (self.proposal_number)
        else:
            return "local-user"

    def get_base_data_directory(self):
        """
        Returns the base data directory taking the 'contextual'
        information into account, such as if the current user
        is inhouse.

        :returns: The base data path.
        :rtype: str
        """
        user_category = ""
        directory = ""

        if self.session_start_date:
            start_time = self.session_start_date.split(" ")[0]  # .replace('-', '')
        else:
            # PL. To avoid mixing users directory if they restart the application
            # after midnight but before 8 AM, the directory date doesn't change:
            _local_time = time.localtime()
            if _local_time[3] > 7:
                start_time = time.strftime("%Y-%m-%d")
            else:
                # subtract 8 hours to current date to get yesterday's date.
                _local_time = time.gmtime((time.time() - 8 * 60 * 60))
                start_time = time.strftime("%Y-%m-%d", _local_time)

        if self.is_inhouse():
            # directory = os.path.join(self.base_directory, self.endstation_name,
            #                         self.get_user_category(), self.get_proposal(),
            #                         start_time)
            directory = os.path.join(
                self.base_directory,
                start_time,
                self.proposal_number,
                self.get_proposal_number(),
            )
        else:
            # directory = os.path.join(self.base_directory, self.get_user_category(),
            #                         self.get_proposal(), self.endstation_name,
            #                         start_time)
            logging.debug("SoleilSession self.base_directory %s" % self.base_directory)
            logging.debug("SoleilSession start_time %s" % start_time)
            logging.debug(
                "SoleilSession self.proposal_number %s" % self.proposal_number
            )
            logging.debug(
                "SoleilSession self.get_proposal_number() %s"
                % self.get_proposal_number()
            )
            directory = os.path.join(
                self.base_directory, start_time, self.get_proposal_number()
            )

        return directory

    # def get_rawdata_directory(self, directory=None):
    #    if directory is None:
    #        thedir = self.get_base_data_directory()
    #    else:
    #        thedir = directory
    #    if 'RAW_DATA' not in thedir:
    #        thedir = os.path.join(thedir, 'ARCHIVE')
    #    return thedir

    def get_archive_directory(self, directory=None):
        if directory is None:
            thedir = self.get_base_data_directory()
        else:
            thedir = directory

        if "RAW_DATA" in thedir:
            thedir = thedir.replace("RAW_DATA", "ARCHIVE")
        else:
            thedir = os.path.join(thedir, "ARCHIVE")

        return thedir

    def get_ruche_info(self, path):
        if self.is_inhouse(self.username):
            usertype = "soleil"
        else:
            usertype = "users"

        basedir = os.path.dirname(path)
        ruchepath = basedir.replace(
            self["file_info"].get_property("base_directory"), ""
        )
        if ruchepath and ruchepath[0] == os.path.sep:
            ruchepath = ruchepath[1:]

        infostr = "%s %s %s %s %s %s\n" % (
            usertype,
            self.username,
            self.user_id,
            self.group_id,
            basedir,
            ruchepath,
        )
        return infostr


def test():
    hwr = HWR.get_hardware_repository()
    hwr.connect()

    sess = HWR.beamline.session

    sess.set_user_info("mx2014", "143301", "14330", "20100023")

    path = "/927bis/ccd/2015_Run2/visitor/mx2014/px2/20150120/ARCHIVE/mx2014/mx2014_2_4.snapshot.jpeg"
    ispyb_path = sess.path_to_ispyb(path)

    print(path)
    print("  will become ")
    print(ispyb_path)

    # print sess.get_ruche_info(path)


if __name__ == "__main__":
    test()
