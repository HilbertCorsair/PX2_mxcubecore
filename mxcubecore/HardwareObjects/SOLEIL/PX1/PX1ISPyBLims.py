import logging
import os
import re
import math
from typing import (
    Dict,
    List,
    Optional,
)
import time
from datetime import datetime , timedelta

from zeep.helpers import serialize_object
from zeep.exceptions import Fault
import logging
from urllib.error import URLError
from pprint import pformat
from mxcubecore import HardwareRepository as HWR
from mxcubecore.HardwareObjects.abstract.ISPyBDataAdapter import (
    ISPyBDataAdapter,
    _CONNECTION_ERROR_MSG,
)
from mxcubecore.HardwareObjects.ProposalTypeISPyBLims import ProposalTypeISPyBLims
from mxcubecore.model.lims_session import (
    Lims,
    LimsSessionManager,
)
from mxcubecore.model.lims_session import Session as lims_Session

log = logging.getLogger("ispyb_client")

LAZY_SESSION_PREFIX = "lazy"


def _get_lazy_session_id(proposal: Dict) -> str:
    prop_id = proposal["proposalId"]
    return f"{LAZY_SESSION_PREFIX}{prop_id}"


def _is_lazy_session_id(session_id: str) -> bool:
    return session_id.startswith(LAZY_SESSION_PREFIX)


def _check_ispyb_error_message(response):
    def _expected_ispyb_err_msg(error_msg):
        import re

        match = re.match("^JBAS011843: Failed instantiate.*ldap.*ispyb", error_msg)
        return match is not None

    #
    # check that we got the 'expected' error message on invalid credentials,
    # otherwise log the error message, so we don't swallow new error messages
    #
    if _expected_ispyb_err_msg(response.text):
        # all is fine
        return

    log.warning(
        "unexpected response from ISPyB\n"
        + f"{response.status_code} {response.reason}\n{response.text}"
    )


def _create_session_object(proposal, session_id: str, beamline_name: str) -> lims_Session:
    # Not to be confused with ldap Session from HardwareObjects/Session (inherited by SOLEILSession)
    return lims_Session(
        proposal_id=proposal["proposalId"],
        code=proposal["code"],
        number=proposal["number"],
        session_id=session_id,
        beamline_name=beamline_name,
        title=proposal["title"],
        #
        # At MAXIV we don't care if a session is scheduled
        # or not, mark all sessions as scheduled.
        #
        is_scheduled_time=True,
        is_scheduled_beamline=True,
    )


class CustomISPyBDataAdapter(ISPyBDataAdapter):
    """SOLEIL/PX1 extensions to the standard ISPyB SOAP adapter."""

    def __init__(self, ws_root, ws_username, ws_password, beamline_name):
        super().__init__(ws_root, ws_username, ws_password, beamline_name)

    def trace(fun):
        def _trace(*args):
            log_msg = "lims client " + fun.__name__ + " called with: "

            for arg in args[1:]:
                try:
                    log_msg += pformat(arg, indent = 4, width = 80) + ', '
                except:
                    pass

            logging.getLogger("ispyb_client").debug(log_msg)
            result = fun(*args)

            try:
                result_msg = "lims client " + fun.__name__ + \
                    " returned  with: " + pformat(result, indent = 4, width = 80)
            except:
                pass

            logging.getLogger("ispyb_client").debug(result_msg)
            return result

        return _trace


    def convert_to_dict(self, zeep_obj):
        # Convert the zeep object to a dictionary
        proposal_dict = serialize_object(zeep_obj, dict)

        def utf_encode(obj):
            if isinstance(obj, str):
                return obj.encode('utf-8')
            elif isinstance(obj, dict):
                return {k: utf_encode(v) for k, v in obj.items()}
            elif isinstance(obj, (list, tuple)):
                return [utf_encode(item) for item in obj]
            return obj

        # Then wrap it in the 'Proposal' key and encode
        return utf_encode(proposal_dict)

    @trace
    def get_proposal(self, proposal_number, proposal_code = "mx"):
        """
        Returns the tuple (Proposal, Person, Laboratory, Session, Status).
        Containing the data from the coresponding tables in the database
        the status of the database operations are returned in Status.

        :param proposal_code: The proposal code
        :type proposal_code: str
        :param proposal_number: The proposal number
        :type propsoal_number: int

        :returns: The dict (Proposal, Person, Laboratory, Sessions, Status).
        :rtype: dict
        """
        logging.getLogger("HWR").debug("ISPyB. Obtaining proposal for code=%s / prop_number=%s" % (proposal_code, proposal_number))

        if self._shipping:
            try:
                try:
                    person = self._shipping.service.\
                             findPersonByProposal(proposal_code,
                                                  proposal_number)

                    if not person:
                        person = {}
                    logging.getLogger("HWR").debug("ISPyB. person is = %s" % (person))

                except Fault as e:
                    logging.getLogger("ispyb_client").error("=======================PERSON==============================")
                    logging.getLogger("ispyb_client").exception(str(e))
                    logging.getLogger("ispyb_client").error("===========================================================")
                    person = {}

                try:
                    proposal = self._shipping.service.\
                        findProposal(proposal_code,
                                     proposal_number)

                    if proposal:
                        proposal.code = proposal_code
                    else:
                        return {'Proposal': {},
                                'Person': {},
                                'Laboratory': {},
                                'Session': {},
                                'status': {'code':'error'}}

                    logging.getLogger("HWR").debug("ISPyB. proposal is = %s" % proposal.proposalId)

                except Exception as e:
                    logging.getLogger("ispyb_client").error("=======================PROPOSAL==============================")
                    logging.getLogger("ispyb_client").exception(str(e))
                    logging.getLogger("ispyb_client").error("=============================================================")
                    return {'Proposal': {},
                            'Person': {},
                            'Laboratory': {},
                            'Session': {},
                            'status': {'code':'error'}}

                try:
                    lab = self._shipping.service.\
                        findLaboratoryByCodeAndNumber(proposal_code,
                                                      proposal_number)
                    if not lab:
                        lab = {}

                    logging.getLogger("HWR").debug("ISPyB. lab is = %s" % lab)

                except Fault as e:
                    logging.getLogger("ispyb_client").error("=======================LAB==============================")
                    logging.getLogger("ispyb_client").exception(str(e))
                    logging.getLogger("ispyb_client").error("========================================================")

                    lab = {}
                try:
                    res_sessions = self._collection.service.\
                        findSessionsByProposalAndBeamLine(proposal_code,
                                                          proposal_number,
                                                          self.beamline_name)
                    sessions = []

                    # Handels a list of sessions
                    for session in res_sessions:
                        if session is not None :
                            try:
                                session.startDate = \
                                    datetime.strftime(session.startDate,
                                                      "%Y-%m-%d %H:%M:%S")
                                session.endDate = \
                                    datetime.strftime(session.endDate,
                                                      "%Y-%m-%d %H:%M:%S")
                            except:
                                pass

                            sessions.append(self.convert_to_dict(session))

                    if not sessions:
                        sessions = []
                except Fault as e:
                    logging.getLogger("ispyb_client").error("=======================SESSION==============================")
                    logging.getLogger("ispyb_client").exception(str(e))
                    logging.getLogger("ispyb_client").error("============================================================")
                    sessions = []

            except URLError:
                logging.getLogger("ispyb_client").error("=======================CONNECTION==============================")
                logging.getLogger("ispyb_client").exception(_CONNECTION_ERROR_MSG)
                logging.getLogger("ispyb_client").error("===============================================================")
                return {'Proposal': {},
                        'Person': {},
                        'Laboratory': {},
                        'Session': {},
                        'status': {'code':'error'}}

            return  {'Proposal': self.convert_to_dict(proposal),
                     'Person': self.convert_to_dict(person),
                     'Laboratory': self.convert_to_dict(lab),
                     'Session': sessions,
                     'status': {'code':'ok'}}

        else:

            logging.getLogger("ispyb_client").\
                exception("Error in get_proposal: Could not connect to server," + \
                          " returning empty proposal")

            return {'Proposal': {},
                    'Person': {},
                    'Laboratory': {},
                    'Session': {},
                    'status': {'code':'error'}}


    @trace
    def get_proposal_by_username(self, username):
        proposal_code   = ""
        proposal_number = 0

        empty_dict = {'Proposal': {}, 'Person': {}, 'Laboratory': {}, 'Session': {}, 'status': {'code':'error'}}

        if not self._shipping:
           logging.getLogger("ispyb_client").\
                warning("Error in get_proposal: Could not connect to server," + \
                          " returning empty proposal")
           return empty_dict


        try:
            try:
                person = self._shipping.service.findPersonByLogin(username, self.beamline_name)
            except Fault as e:
                logging.getLogger("ispyb_client").warning(str(e))
                person = {}

            try:
                proposal = self._shipping.service.findProposalByLoginAndBeamline(username, self.beamline_name)
                if not proposal:
                    logging.getLogger("ispyb_client").warning("Error in get_proposal: No proposal has been found to  the user, returning empty proposal")
                    return empty_dict
                proposal_code   = proposal.code
                proposal_number = proposal.number
            except Fault as  e:
                logging.getLogger("ispyb_client").warning(str(e))
                proposal = {}

            try:
                lab = self._shipping.service.findLaboratoryByCodeAndNumber(proposal_code, proposal_number)
            except Fault as e:
                logging.getLogger("ispyb_client").warning(str(e))
                lab = {}

            try:
                res_sessions = self._collection.service.\
                    findSessionsByProposalAndBeamLine(proposal_code,
                                                           proposal_number,
                                                           self.beamline_name)
                sessions = []

                # Handels a list of sessions
                for session in res_sessions:
                    if session is not None :
                        try:
                            session.startDate = \
                                datetime.strftime(session.startDate,
                                                  "%Y-%m-%d %H:%M:%S")
                            session.endDate = \
                                datetime.strftime(session.endDate,
                                                  "%Y-%m-%d %H:%M:%S")
                        except:
                            pass

                        sessions.append(utf_encode(dict(session)))

            except Fault as e:
                logging.getLogger("ispyb_client").warning(str(e))
                sessions = []

        except URLError:
            logging.getLogger("ispyb_client").warning(_CONNECTION_ERROR_MSG)
            return empty_dict


        logging.getLogger("ispyb_client").info( str(sessions) )

        return  {'Proposal': self.convert_to_dict(proposal),
                    'Person': self.convert_to_dict(person),
                    'Laboratory': self.convert_to_dict(lab),
                    'Session': sessions,
                    'status': {'code':'ok'}}

    def check_to_string(self, b_obj):
        if isinstance(b_obj, str):
            s = b_obj
        else:
            s = b_obj.decode("utf-8")
        return s

    def get_todays_session(self, prop):

        try:
            sessions=prop['Session']
        except KeyError:
            sessions=None

        # Check if there are sessions in the proposal
        todays_session=None
        if sessions is None or len(sessions)==0:
            pass
        else:
            # Check for today's session
            for session in sessions:

                beamline=self.check_to_string(session['beamlineName'])
                start_date=self.check_to_string(session['startDate'])
                end_date= self.check_to_string(session['endDate'])
                #start_date = start_date.split()[0]
                #end_date = end_date.split()[0]

                start_struct=time.strptime(start_date,"%Y-%m-%d %H:%M:%S")
                end_struct=time.strptime(end_date,"%Y-%m-%d %H:%M:%S")

                start_time=time.mktime(start_struct)
                end_time=time.mktime(end_struct)
                current_time=time.time()
                # Check beamline name (case-insensitive: beamline_name now comes
                # from HWR.beamline.session config and may differ in case from ISPyB)
                if beamline.upper()==self.beamline_name.upper():

                    # Check date
                    if current_time>=start_time and current_time<=end_time:
                        todays_session=session
                        # Adding extra info to pass along
                        todays_session['proposalNumber']=prop['Proposal']['number']
                        todays_session['proposalTitle']=prop['Proposal']['title']
                        todays_session['proposalCode']=prop['Proposal']['code']


        if todays_session:
            new_session_flag= False
            session_id=todays_session['sessionId']
            logging.getLogger('HWR').debug('getting local contact for %s' % session_id)
            #localcontact=self.get_session_local_contact(session_id)

        else :
            new_session_flag= True
            current_time=time.localtime()
            start_time=time.strftime("%Y-%m-%d 00:00:00", current_time)
            end_time=time.mktime(current_time)+60*60*24
            tomorrow=time.localtime(end_time)
            end_time=time.strftime("%Y-%m-%d 07:59:59", tomorrow)


            # Create a session
            new_session_dict={}
            new_session_dict['proposalId']=prop['Proposal']['proposalId']
            new_session_dict['proposalNumber']=prop['Proposal']['number']
            new_session_dict['proposalTitle']=prop['Proposal']['title']
            new_session_dict['proposalCode']=prop['Proposal']['code']


            new_session_dict['startDate']=start_time
            new_session_dict['endDate']=end_time
            new_session_dict['beamlineName']=self.beamline_name
            new_session_dict['scheduled']=0
            new_session_dict['nbShifts']=3
            new_session_dict['comments']="Session created by the BCM"
            session_id=self.create_session(new_session_dict)
            new_session_dict['sessionId']=session_id

            todays_session=new_session_dict
            localcontact=None
            logging.getLogger('HWR').debug('create new session')

        # Hack to bypass self.session_hwobj which is not available here for now
        is_inhouse = True #self.session_hwobj.is_inhouse(prop['Proposal']["code"], prop['Proposal']["number"])
        return {"session": todays_session,"new_session_flag":new_session_flag, "is_inhouse": is_inhouse}


    def __find_sample(self, sample_ref_list, code = None, location = None):
        """
        Returns the sample with the matching "search criteria" <code> and/or
        <location> with-in the list sample_ref_list.

        The sample_ref object is defined in the head of the file.

        :param sample_ref_list: The list of sample_refs to search.
        :type sample_ref: list

        :param code: The vial datamatrix code (or bar code)
        :param type: str

        :param location: A tuple (<basket>, <vial>) to search for.
        :type location: tuple
        """
        for sample_ref in sample_ref_list:

            if code and location:
                if sample_ref.code == code and \
                        sample_ref.container_reference == location[0] and \
                        sample_ref.sample_reference == location[1]:
                    return sample_ref
            elif code:
                if sample_ref.code == code:
                    return sample_ref
            elif location:
                if sample_ref.container_reference == location[0] and \
                       sample_ref.sample_reference == location[1]:
                    return sample_ref

        return None


    #@trace



    @trace
    def get_session_samples(self, proposal_id, session_id, sample_refs):
        """
        Retrives the list of samples associated with the session <session_id>.
        The samples from ISPyB is cross checked with the ones that are
        currently in the sample changer.

        The datamatrix code read by the sample changer is used in case
        of conflict.

        :param proposal_id: ISPyB proposal id.
        :type proposal_id: int

        :param session_id: ISPyB session id to retreive samples for.
        :type session_id: int

        :param sample_refs: The list of samples currently in the
                            sample changer. As a list of sample_ref
                            objects
        :type sample_refs: list (of sample_ref objects).

        :returns: A list with sample_ref objects.
        :rtype: list
        """
        if self._tools_ws:
            sample_references = []
            session = self.get_session(session_id)
            response_samples = []

            for sample_ref in sample_refs:
                sample_reference = SampleReference(*sample_ref)
                sample_references.append(sample_reference)

            try:
                response_samples = self._tools_ws.service.\
                    findSampleInfoLightForProposal(proposal_id,
                                                   self.beamline_name)

            except Fault as e:
                logging.getLogger("ispyb_client").exception(str(e))
            except URLError:
                logging.getLogger("ispyb_client").exception(_CONNECTION_ERROR_MSG)

            samples = []
            for sample in response_samples:
                try:
                    loc = [None, None]
                    try:
                      loc[0]=int(sample.containerSampleChangerLocation)
                    except:
                      pass
                    try:
                      loc[1]=int(sample.sampleLocation)
                    except:
                      pass

                    # Unmatched sample, just catch and do nothing
                    # (dont remove from sample_ref)
                    if not sample.code and \
                            not sample.sampleLocation:
                        pass
                    # Sample location and code was found in ISPyB and they match
                    # with the sample changer.
                    elif sample.code and sample.sampleLocation:
                        sc_sample = \
                            self.__find_sample(sample_references,
                                               code = sample.code,
                                               location = loc)

                        # The sample codes dose not match
                        if not sc_sample:
                            sc_sample = self.__find_sample(sample_references,
                                                           location = loc)

                            if sc_sample.code != '':
                                sample.code = sc_sample.code

                        sample_references.remove(sc_sample)


                    # Only location was found, update with the code
                    # from sample changer if it exists.
                    elif sample.sampleLocation:
                        sc_sample = \
                            self.__find_sample(sample_references,
                                               location = loc)
                        if sc_sample:
                            sample.sampleCode = sc_sample.code
                            sample_references.remove(sc_sample)

                    # Sample code was found in ISPyB but dosent match with
                    # the samplechanger at given location
                    #
                    # Use the information from the sample changer.
                    else:
                        #Use sample changer code for sample  ?
                        sample.containerSampleChangerLocation = \
                            sample_references.containter_referance
                        sample.sampleLocation = \
                            sample_references.sample_reference

                        loc = (int(sample.containerSampleChangerLocation),
                               int(sample.sampleLocation))

                        sc_sample = \
                            self.__find_sample(sample_references,
                                               location = loc)
                        if sc_sample:
                            sample.code = sc_sample.code
                            sample_references.remove(sc_sample)


                    samples.append(utf_encode(dict(sample)))

                except:
                    pass


            # Add the unmatched samples to the result from ISPyB
            for sample_ref in sample_references:
                samples.append(
                    {'code': sample_ref.code,
                     'location': sample_ref.sample_reference,
                     'containerSampleChangerLocation': sample_ref.container_reference})
                #  samples.append(
            return {'loaded_sample': samples,
                    'status': {'code':'ok'}}
        else:
            logging.getLogger("ispyb_client").\
                exception("Error in get_session_samples: could not connect " + \
                          "to server")


    @trace
    def get_bl_sample(self, bl_sample_id):
        """
        Fetch the BLSample entry with the id bl_sample_id

        :param bl_sample_id:
        :type bl_sample_id: int

        :returns: A BLSampleWSValue, defined in the wsdl.
        :rtype: BLSampleWSValue

        """

        if self._tools_ws:

            try:
                result = self._tools_ws.service.findBLSample(bl_sample_id)
            except Fault as e:
                logging.getLogger("ispyb_client").exception(str(e))
            except URLError:
                logging.getLogger("ispyb_client").exception(_CONNECTION_ERROR_MSG)

            return utf_encode(dict(result))
        else:
            logging.getLogger("ispyb_client").\
                exception("Error in get_bl_sample: could not connect to server")

    @trace
    def create_session(self, session_dict):
        """
        Create a new session for "current proposal", the attribute
        porposalId in <session_dict> has to be set (and exist in ISPyB).

        :param session_dict: Dictonary with session parameters.
        :type session_dict: dict

        :returns: The session id of the created session.
        :rtype: int
        """
        if self._collection:

            try:
                try:
                    session_dict["startDate"]  = datetime.\
                    strptime(session_dict["startDate"] , "%Y-%m-%d %H:%M:%S")
                    session_dict["endDate"] = datetime.\
                    strptime(session_dict["endDate"], "%Y-%m-%d %H:%M:%S")
                    session = self._collection.service.\
                    storeOrUpdateSession(session_dict)
                    # changing back to string representation of the dates,
                    # since the session_dict is used after this method is called,
                    session_dict["startDate"]  = datetime.\
                    strftime(session_dict["startDate"] , "%Y-%m-%d %H:%M:%S")
                    session_dict["endDate"] = datetime.\
                    strftime(session_dict["endDate"], "%Y-%m-%d %H:%M:%S")

                except:
                    session_dict["__values__"]["startDate"] =  datetime. strptime( session_dict["__values__"]["startDate"] , "%Y-%m-%d %H:%M:%S")
                    session_dict["__values__"]["endDate"] =  datetime. strptime( session_dict["__values__"]["endDate"] , "%Y-%m-%d %H:%M:%S")
                    session = self._collection.service.storeOrUpdateSession(session_dict["__values__"])


            except Fault as e:
                session = {}
                logging.getLogger("ispyb_client").exception(str(e))
            except URLError:
                logging.getLogger("ispyb_client").exception(_CONNECTION_ERROR_MSG)

            return session
        else:
            logging.getLogger("ispyb_client").\
                exception("Error in create_session: could not connect to server")


    @trace
    def update_session(self, session_dict):
        """
        Update the session with the data in <session_dict>, the attribute
        sessionId in <session_dict> must be set.

        Warning: Missing attibutes in <session_dict> will set to null,
                 this could leed to loss of data.

        :param session_dict: The session to update.
        :type session_dict: dict

        :returns: None
        """
        if self._collection:
            return self.create_session(session_dict)
        else:
            logging.getLogger("ispyb_client").\
                exception("Error in update_session: could not connect to server")


class PX1ISPyBLims(ProposalTypeISPyBLims):
    def __init__(self, name):
        super().__init__(name)
        self.login_type = "Proposal"
        # Deferred SOAP adapter (see the `adapter` property below).
        self._adapter = None

    def init(self):
        # PX1 owns its own init: ISPyB is just SOAP plumbing here, with no LDAP
        # role or Session child. LDAP lives under the beamline-level Session
        # (HWR.beamline.session.ldap_ho). We reimplement what
        # ISPyBAbstractLims.init() would do, minus the auth-coupling block.
        self.beamline_name = HWR.beamline.session.beamline_name
        self.samples = []
        self._translations = {}

        self.authServerType = self.get_property("authServerType") or "ldap"
        self.loginTranslate = self.get_property("loginTranslate", default_value=True)
        self.ws_root = self.get_property("ws_root")
        self.ws_username = self.get_property("ws_username") or None
        pwd = self.get_property("ws_password")
        self.ws_password = str(pwd) if pwd else None
        self.base_result_url = self.get_property("base_result_url")
        self.site = self.get_property("site")
        # SOLEIL: ISPyB is reached directly (no Squid proxy — see _build_data_adapter).
        self.proxy = {}
        # Lazy adapter: self.adapter assignment goes through the setter and stays None
        # until first access (login / get_samples / store_data_collection / ...).
        self.adapter = self._create_data_adapter()

    @property
    def adapter(self) -> ISPyBDataAdapter:
        # Deferred-connection: the SOAP adapter (and its zeep WSDL handshake) is
        # built on first use rather than at app start, so users can launch MXCuBE
        # without ISPyB being reachable. A failed build raises and is not cached,
        # so the next access retries.
        if self._adapter is None:
            self._adapter = self._build_data_adapter()
        return self._adapter

    @adapter.setter
    def adapter(self, value):
        # Accept assignment (including the None set by ISPyBAbstractLIMS.init()
        # via `self.adapter = self._create_data_adapter()`) without losing laziness.
        self._adapter = value

    def _create_data_adapter(self):
        # Override the parent's eager builder: returning None here keeps
        # ISPyBAbstractLIMS.init() from triggering a SOAP connection at startup.
        # The real adapter is built lazily in `_build_data_adapter()` on first use.
        return None

    def _build_data_adapter(self) -> ISPyBDataAdapter:
        # SOLEIL: ISPyB is an internal host reached directly (NOT through the Squid
        # proxy, which can't resolve internal *.synchrotron-soleil.fr names). Matches
        # the sister repo ../mxcubecore_SOLEIL_PX1.
        adapter = CustomISPyBDataAdapter(
            self.ws_root.strip(),
            self.ws_username,
            self.ws_password,
            self.beamline_name,
        )
        if not adapter._shipping and not adapter.initialize_services():
            raise ConnectionError(_CONNECTION_ERROR_MSG)
        return adapter

    def store_data_collection(self, mx_collection, bl_config=None):
        return self.adapter.store_data_collection(mx_collection, bl_config)

    def get_samples(self, lims_name=None):
        # lims_name accepted for parent API compatibility; PX1 keys off the active proposal.
        # NO_ISPYB dev bypass: no ISPyB samples available offline.
        if os.environ.get("NO_ISPYB"):
            return []
        proposal_id = self.session_manager.active_session.proposal_id

        if not self.adapter._tools_ws:
            logging.getLogger("ispyb_client").error(
                "get_samples: ISPyB tools_ws not connected"
            )
            return []

        try:
            response_samples = self.adapter._tools_ws.service.findSampleInfoLightForProposal(
                proposal_id, self.beamline_name
            )
        except Fault as e:
            logging.getLogger("ispyb_client").exception(str(e))
            return []
        except URLError:
            logging.getLogger("ispyb_client").exception(_CONNECTION_ERROR_MSG)
            return []

        if not response_samples:
            return []

        # Raw data from ISPyB contains bytes objects: needs preprocessing.
        response_samples = [self.adapter.convert_to_dict(z) for z in response_samples]
        return [self.repare_bytes_dict(d) for d in response_samples]

    def repare_bytes_dict (self, dct):

        bytes_entries = [(self.check_to_string(k),k,
                      self.check_to_string(v))
                      for k, v in dct.items()
                      if (isinstance(k, bytes)
                      or isinstance(v, bytes))]

        for i in bytes_entries :
            if isinstance(i[1], bytes):
                del dct[i[1]]
                dct[i[0]] = dct[i[2]]

            else:
                dct[i[0]] = i[2]

        dict_entries = [(k, self.repare_bytes_dict(d) )for k,d in [(l,v) for l,v in dct.items() if isinstance(v, dict)]]

        for e in range(len(dict_entries)):
            dct[dict_entries[e][0]] = dict_entries[e][1]
        return dct

        # Then wrap it in the 'Proposal' key and encode
        #return utf_encode(proposal_dict)
    def check_to_string(self, b_obj):
        if isinstance(b_obj, bytes):
            s = b_obj.decode("utf-8")
        else:
            s = b_obj
        return s

    def login(self, login_id, password=None, is_local_host=False) -> LimsSessionManager:
        # SOLEIL ISPyB authenticates by proposal_id alone; password / is_local_host
        # are optional and accepted only for API compatibility. The simpler SOLEIL
        # frontend calls lims.login(login_id) with no password.
        # NO_ISPYB dev bypass: return a synthetic session without touching the SOAP
        # adapter, so the UI loads while ISPyB is unreachable.
        if os.environ.get("NO_ISPYB"):
            return self._offline_login(login_id)
        self.user_name = login_id
        # Accept both "20231234" and "mx20231234"; ISPyB wants code and number apart.
        _, number = self._get_proposal_code_and_number_by_proposal_name(login_id)
        proposal = self.adapter.get_proposal(number)
        if proposal["status"]["code"] != "ok":
            raise RuntimeError(
                "ISPyB lookup failed for proposal mx%s (see ispyb_client log)" % number
            )
        if not proposal["Proposal"]:
            raise RuntimeError("Proposal mx%s not found in ISPyB" % number)
        todays_session = self.adapter.get_todays_session(proposal)
        self.session_manager = self._build_session_manager(
            number, todays_session["session"]
        )
        return self.session_manager

    def _offline_login(self, login_id) -> LimsSessionManager:
        # NO_ISPYB dev bypass: build a synthetic session manager reusing
        # _build_session_manager so field parity with the real login is guaranteed.
        # self.adapter is never accessed, so no SOAP/zeep connection is attempted.
        self.user_name = login_id
        code, number = self._get_proposal_code_and_number_by_proposal_name(login_id)
        now = datetime.now()
        synthetic_session = {
            "sessionId": "0",
            "proposalId": "0",
            "proposalTitle": f"OFFLINE session ({login_id})",
            "proposalCode": code,
            "proposalNumber": number,
            "startDate": now.strftime("%Y-%m-%d %H:%M:%S"),
            "endDate": (now + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
        }
        logging.getLogger("HWR").warning(
            "NO_ISPYB set: returning synthetic LIMS session for %s" % login_id
        )
        self.session_manager = self._build_session_manager(login_id, synthetic_session)
        return self.session_manager

    def _build_session_manager(self, login_id, ispyb_session) -> LimsSessionManager:
        to_str = self.check_to_string
        start_dt = datetime.strptime(
            to_str(ispyb_session["startDate"]), "%Y-%m-%d %H:%M:%S"
        )
        end_dt = datetime.strptime(
            to_str(ispyb_session["endDate"]), "%Y-%m-%d %H:%M:%S"
        )

        session = lims_Session(
            session_id = str( ispyb_session["sessionId"] ),
            beamline_name=self.beamline_name,
            proposal_id = str( ispyb_session["proposalId"] ),
            proposal_name=f"mx{login_id}",
            title=to_str(ispyb_session["proposalTitle"]),
            code=to_str(ispyb_session["proposalCode"]),
            number=to_str(ispyb_session["proposalNumber"]),
            start_date=start_dt.strftime("%Y%m%d"),
            start_time=start_dt.strftime("%H:%M:%S"),
            end_date=end_dt.strftime("%Y%m%d"),
            end_time=end_dt.strftime("%H:%M:%S"),
            start_datetime=datetime.now(),
            end_datetime=datetime.now() + timedelta(days=1),
            nb_shifts="3",
            scheduled="3",
            is_rescheduled=False,
            is_scheduled_time=True,
            is_scheduled_beamline=True,
        )
        manager = LimsSessionManager()
        manager.active_session = session
        manager.sessions = [session]
        return manager

    def get_lims_name(self) -> List[Lims]:
        return [
            Lims(
                name="ISPyB",
                description="Information System for protein Crystallographic Beamlines",
            )
        ]

    def set_active_session_by_id(self, session_id: str) -> lims_Session:
        """
        Sets session with session_id to active session

        Args:
            session_id: session id
        """

        def find_session() -> Optional[lims_Session]:
            for session in self.session_manager.sessions:
                if session.session_id == session_id:
                    self.session_manager.active_session = session

                    return session

            # session not found
            return None

        def replace_lazy(sessions: List[lims_Session], new_session: lims_Session):
            def gen():
                for session in sessions:
                    if session.session_id == session_id:
                        yield new_session
                    else:
                        yield session

            return list(gen())

        session = find_session()
        if session is None:
            raise Exception(f"no session with ID {session_id} found")

        #
        # user selected a session that does not exist yet,
        # ask ISPyB to create it
        #
        if _is_lazy_session_id(str(session_id)):
            session = self.adapter.create_session(
                session.proposal_id, session.beamline_name
            )
            # replace the old lazy-session object,
            # with the new proper-session object
            self.session_manager.sessions = replace_lazy(
                self.session_manager.sessions, session
            )

        return session

    def path_to_ispyb(self, path):
        return HWR.beamline.session.path_to_ispyb( path )


    def prepare_collect_for_lims(self, mx_collect_dict):
        # Attention! directory passed by reference. modified in place

        self.adapter._update_data_collection(mx_collect_dict)

        for i in range(4):
            try:
                prop = f'xtalSnapshotFullPath{i+1}'
                orig_prop = f'xtalSnapshotOrigPath{i+1}'
                logging.getLogger("HWR").debug(f" checking for snapshot {prop}")
                path = mx_collect_dict[prop]
                ispyb_path = self.path_to_ispyb(path)
                logging.debug(f"SOLEIL ISPyBClient - {prop} is {ispyb_path}")
                mx_collect_dict[orig_prop] = path
                mx_collect_dict[prop] = ispyb_path


            except KeyError:
                pass
            except:
                import traceback
                logging.getLogger("HWR").debug(f" prepare_collect_for_lims. {traceback.format_exc()}")


    def prepare_image_for_lims(self, image_dict):
        for prop in [ 'jpegThumbnailFileFullPath', 'jpegFileFullPath']:
            try:
                path = image_dict[prop]
                ispyb_path = HWR.beamline.session.path_to_ispyb( path )
                image_dict[prop] = ispyb_path
            except:
                pass



