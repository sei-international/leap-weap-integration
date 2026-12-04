import sys
import atexit # to clear LEAP's before scenario script if the run stops early
from errno import WSAEDQUOT
from ntpath import altsep
import win32com.client as win32
import pythoncom # for writing LEAP.AreaSetting(), a property with an argument
import win32gui
import yaml
import time
from winreg import *
from calendar import monthrange
import os # os.path, os.system
from sys import float_info
import psutil
import numpy as np
import re
import getpass #for kill_excel()-function
import datetime
import logging
from collections import OrderedDict # Not necessary with Python 3.7+
import xlsxwriter
import csv
import pandas as pd
import gettext, locale, ctypes
#import shutil
#import zipfile

# Allow a user to "short-circuit" the system language with an environment variable
if os.environ.get('LANG') is not None:
    language = os.environ['LANG']
elif os.environ.get('LANGUAGE') is not None:
    language = os.environ['LANGUAGE']
else:
    language = locale.windows_locale[ctypes.windll.kernel32.GetUserDefaultUILanguage()]
if gettext.find('wave_integration', localedir='locale', languages=[language]) is not None:
    transl = gettext.translation('wave_integration', localedir='locale', languages=[language])
    transl.install()
else:
    gettext.install('wave_integration')
_ = gettext.gettext

# Load gettext and install translator before importing other local scripts
from utils.julia import get_julia_path
from utils.leap_weap import add_leap_data_to_weap_interp, get_leap_timeslice_info, export_leap_hpp_to_weap
from utils.weap_ames import get_weap_ag_results, weap_to_ames_processing

#==================================================================================================#
# Script for integrating WAVE WEAP and LEAP models.
#
# Copyright © 2022-2023: Stockholm Environment Institute U.S.
#==================================================================================================#
# Get a unique run ID based on the UTC timestamp. Expect at least one second between logfiles
# on any given machine, since multiple instances of LEAP & WEAP cannot be run. However, if more
# resolution is needed, add "_%f" at the end to include milliseconds.
run_uuid = datetime.datetime.now(tz=datetime.timezone.utc).strftime("%Y-%m-%dUTC%H_%M_%S")
logfile = "wave_integration_" + run_uuid + ".log"
print('Sending to log file "{f}"'.format(f = logfile), flush = True)
logging.basicConfig(filename=logfile,
                    format='[%(asctime)s.%(msecs)03d]%(levelname)s:%(message)s',
                    encoding='utf-8',
                    level=logging.INFO,
                    datefmt='%Y-%m-%d %H:%M:%S')

tst = time.time()

##############################################################
#
# Functions used by the main routine
#
##############################################################
# Convert number of seconds into HH::MM::SS
def hms_from_sec(dt):
    dtn = round(dt)
    h = dtn // 3600
    m = dtn % 3600 // 60
    s = dtn % 3600 % 60
    return '{:02}:{:02}:{:02}'.format(h,m,s)

# function that enumerates windows
def windowEnumerationHandler(hwnd, top_windows):
    top_windows.append((hwnd, win32gui.GetWindowText(hwnd)))

def get_list_separator():
    aReg = ConnectRegistry(None, HKEY_CURRENT_USER)
    aKey = OpenKey(aReg, r"Control Panel\International")
    val = QueryValueEx(aKey, "sList")[0]
    return val

# function that brings leap to front
def BringToFront(app_name, shell):
    top_windows = []
    win32gui.EnumWindows(windowEnumerationHandler, top_windows)
    for i in top_windows:
        if app_name in i[1]: # needs to be kept up to date, but is not version sensitive
            shell.AppActivate(i[1])
            break

# function that sleeps sleep_app while wait_app.ProgramStarted <> true. wait_app and sleep_app should be LEAP/WEAP application objects.
def wait_apps(wait_app, sleep_app):
    while not wait_app.ProgramStarted:
        sleep_app.Sleep(1000)

# function that checks branch-variable-unit combination exists in app (WEAP or LEAP)
def check_branch_var(app, branch_path, variable, unit) :
    check_passed = False
    app_name = repr(app)[11:15]
    if app_name == 'LEAP' :
        if app.Branches.Exists(branch_path) :
            if app.Branches(branch_path).VariableExists(variable) :
                if app.Branches(branch_path).Variable(variable).DataUnitText.casefold() == unit.casefold() : # LEAP 2027 writes "No data", config.yml "No Data"
                    check_passed = True
    if app_name == 'WEAP' :
        if app.BranchExists(branch_path) :
            if app.Branch(branch_path).VariableExists(variable) :
                if app.Branch(branch_path).Variable(variable).ScaleUnit.casefold() == unit.casefold() :
                    check_passed = True
    if not check_passed :
        msg = _('The active {a} area does not contain the required variable {b}:{v} with unit {v}. Please check the area and try again. Exiting...').replace('with unit {v}', 'with unit {u}').format(a = app_name, b = branch_path, v = variable, u = unit)
        logging.error(msg)
        sys.exit(msg)
        #leap.CloseProgressBar()
        #msg = _('The active {a} area does not contain the required variable {b}:{v} with unit {v}. Please check the area and try again. Exiting...').format(a = app_name, b = branch_path, v = variable, u = unit)
        #logging.error(msg)
        #sys.exit(msg)

# function that checks whether region (this argument should be a region name) exists in the active LEAP area. If it does, enables calculations for region.
def check_region(leap, region) :
    check_passed = False
    if leap.Regions.Exists(region) :
        leap.Regions(region).ResultsShown = True
        check_passed = True
    if not check_passed :
        leap.CloseProgressBar()
        msg = _('Could not enable calculations for region {r} in the active LEAP area. Please check the area and try again. Exiting...').format(r = region)
        logging.error(msg)
        sys.exit(msg)

# function that disables all scenarios in current area in app (which should be a LEAP or WEAP application object).
def disable_all_scenario_calcs(app):
    for s in app.Scenarios :
        s.ResultsShown = False

# function that returns an array of years calculated in LEAP.
def get_leap_calc_years(app) :
    leap_calculated_years = []
    last_index = -1
    for y in range(app.FirstScenarioYear, app.EndYear+1) :
        if y % app.resultsEvery == 0:
            leap_calculated_years.append(y)
            last_index += 1
    return leap_calculated_years
    
def get_leap_region_ids(leap) :
    leap_region_ids = {}
    for r in leap.Regions:
        leap_region_ids[r.Name] = r.ID
    return leap_region_ids
    
def get_leap_scenario_ids(leap) :
    leap_scenario_ids = {}
    for s in leap.Scenarios:
        leap_scenario_ids[s.Name] = s.ID
    return leap_scenario_ids

# Convert a "long" index based on looping over multiple lists into corresponding elements from the different lists
def index_to_elements(i, *lists_tuple):
    lists = list(reversed(list(lists_tuple)))
    elements = []
    i_rem = i
    for (l, llen) in zip(lists, [len(l) for l in lists]):
        elements.append(l[i_rem % llen])
        i_rem //= llen
    return list(reversed(elements))

# Generate a "long" index from multiple lists
def elements_to_index(elements, *lists_tuple):
    lists = list(lists_tuple)
    lengths = [len(l) for l in lists]
    locs = [l.index(e) for (e, l) in zip(elements, lists)]
    i = 0
    m = 1
    for j in reversed(range(len(lists))):
        i += m * locs[j]
        m *= lengths[j]
    return i

# function to clear out any running instances of Excel in this user account (no return value)
def kill_excel():
    ps_re = re.compile(r'excel', flags=re.IGNORECASE)
    current_user = getpass.getuser()

    for proc in psutil.process_iter(['pid', 'name', 'username']):
        try:
            if proc.info['name'] and ps_re.search(proc.info['name']):
                if proc.info['username'] == current_user:
                    proc.kill()
                    print(f"Killed Excel process {proc.pid} owned by {current_user}")
                else:
                    # Skip processes from other users
                    print(f"Skipping Excel process {proc.pid} owned by {proc.info['username']}")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

# Reopens the currently active WEAP area by temporarily activating another area, then re-activating the original area. This can
#   work around a WEAP bug that causes weap.Branches calls to fail.
def reopen_weap_area(weap):
    original_area_name = weap.ActiveArea.Name  # Name of WEAP area that was active when this function was called
    area_changed = False  # Indicates whether function changed active WEAP area

    if original_area_name != "Weaping River Basin" and weap.Areas.Exists("Weaping River Basin"):
        # Weaping River Basin is small, so switching to it should be quick; use it by default
        weap.ActiveArea = "Weaping River Basin"
        area_changed = True
    elif weap.Areas.Count > 1:
        for a in weap.Areas:
            if a.Name != original_area_name:
                weap.ActiveArea = a.Name
                area_changed = True
                break
    else:
        logging.info("Attempted to reopen WEAP area but could not because there are no other areas available to open temporarily.")

    if area_changed:
        weap.ActiveArea = original_area_name
# reopen_weap_area(weap)

# functions that read and write LEAP's before scenario script. LEAP 2027 deprecates LEAP.BeforeScenarioCalc and shows a modal
# "Deprecated function" dialog when it is used, which stops an unattended run; AreaSetting("BeforeScenarioCalc") replaces it.
# Writing a property with an argument needs a raw property put in late-bound pywin32. Older LEAP versions fall back to the old property.
def get_leap_beforescenariocalc(leap):
    try:
        return leap.AreaSetting("BeforeScenarioCalc")
    except Exception:
        return leap.BeforeScenarioCalc

def set_leap_beforescenariocalc(leap, value):
    try:
        leap._oleobj_.Invoke(leap._oleobj_.GetIDsOfNames("AreaSetting"), 0, pythoncom.DISPATCH_PROPERTYPUT, 0, "BeforeScenarioCalc", value)
    except Exception:
        leap.BeforeScenarioCalc = value

# function that writes a LEAP variable's expression for a given region and scenario without changing LEAP's active region and
# scenario. Changing LEAP.ActiveRegion makes LEAP redo its region-dependent work, which costs seconds per change in a large area.
# LEAP 2027 makes Variable.ExpressionRS(Region, Scenario) writable; writing a property with arguments needs a raw property put in
# late-bound pywin32. Older LEAP versions fall back to switching region and scenario and writing Variable.Expression.
def set_leap_expression_rs(leap, variable, region, scenario, expression):
    try:
        variable._oleobj_.Invoke(variable._oleobj_.GetIDsOfNames("ExpressionRS"), 0, pythoncom.DISPATCH_PROPERTYPUT, 0, region, scenario, expression)
    except Exception:
        if leap.ActiveRegion != region:
            leap.ActiveRegion = region
        if leap.ActiveScenario != scenario:
            leap.ActiveScenario = scenario
        variable.Expression = expression

# functions that hold LEAP's screen refreshes during long batches of API calls (LEAP 2027 and later). Without them LEAP redraws
# the view after calls such as changing ActiveRegion, which is very slow when a heavy chart is on screen.
# End is also registered to run at exit, so LEAP never stays frozen if the run stops inside a batch.
leap_bulk_update_on = False

def begin_leap_bulk_update(leap):
    global leap_bulk_update_on
    if leap_bulk_update_on: return
    try:
        leap.BeginBulkUpdate()
        leap_bulk_update_on = True
        atexit.register(end_leap_bulk_update, leap)
    except Exception as e:
        logging.warning("Could not start LEAP bulk update ({e}); continuing with screen refreshes.".format(e = e))

def end_leap_bulk_update(leap):
    global leap_bulk_update_on
    if not leap_bulk_update_on: return
    atexit.unregister(end_leap_bulk_update)
    leap_bulk_update_on = False
    try:
        leap.EndBulkUpdate()
    except Exception as e:
        logging.warning("Could not end LEAP bulk update ({e}).".format(e = e))

# function that shows a view that is cheap to redraw (Analysis view on Key Assumptions), so the run doesn't depend on
# whatever view LEAP restored when the area was opened.
def show_light_leap_view(leap):
    try:
        leap.ActiveView = "Analysis"
        leap.ActiveBranch = "Key Assumptions"
    except Exception as e:
        logging.warning("Could not switch LEAP to a light view ({e}); continuing.".format(e = e))

# function that returns True for LEAP versions with area settings (2027 and later). There, writing any area setting, including the
# before scenario script, marks all results out of date (LEAP API help, LEAP.AreaSetting), so LEAP recalculates every scenario
# the next time results are read. The integration then doesn't set a before scenario script: kill_excel() runs before each LEAP calculation instead.
def leap_has_area_settings(leap):
    try:
        leap.AreaSetting("BeforeScenarioCalc")
        return True
    except Exception:
        return False

# function that clears the before scenario script set by the integration procedure. Runs once: after the last iteration, or at exit if the run stops early.
# Does nothing unless the integration procedure set the script (older LEAP versions only).
leap_beforescenariocalc_set = False

def clear_leap_beforescenariocalc(leap):
    global leap_beforescenariocalc_set
    if not leap_beforescenariocalc_set: return
    leap_beforescenariocalc_set = False
    atexit.unregister(clear_leap_beforescenariocalc)
    try:
        set_leap_beforescenariocalc(leap, "")
    except Exception as e:
        logging.warning("Could not clear LEAP area's before scenario script ({e}); clear it in LEAP's area settings before the next run.".format(e = e))

#==================================================================================================#
#                                         MAIN ROUTINE                                             #
#==================================================================================================#
def main_integration():
    """Main code: call to run the integrated models
    
    Input arguments:
        tolerance: A number less than 1 (e.g., 0.1, 0.05) that sets the tolerance for discrepancies between values in subsequent runs
        max_iterations: Maximum iterations if results do not converge
    Returns: Nothing    
    """

    #------------------------------------------------------------------------------------------------------------------------
    #
    # Define constants
    #
    #------------------------------------------------------------------------------------------------------------------------
    LIST_SEPARATOR = get_list_separator() # Windows list separator character (e.g., ",")
    if not len(LIST_SEPARATOR) == 1 :
        leap.CloseProgressBar()
        msg = _('The Windows list separator is longer than 1 character, which is incompatible with the WEAP-LEAP integration procedure. Exiting...')
        logging.error(msg)
        sys.exit(msg)

    CSV_ROW_SKIP = 3 # number of rows to skip in weap csv outputs

    #------------------------------------------------------------------------------------------------------------------------
    #
    # Initialize
    #
    #------------------------------------------------------------------------------------------------------------------------
    # load user configured parameters
    with open(r'config.yml') as file:
        config_params = yaml.full_load(file)

    with open(r'scenarios.yml') as file:
        scenarios = yaml.full_load(file)
        
    tolerance = config_params['Integrated model']['Tolerance']
    max_iterations = config_params['Integrated model']['Maximum iterations']
    if config_params['Integrated model']['Restart'] is None:
        restart = None
    else:
        if config_params['Integrated model']['Restart']==0: 
            restart = None
        else :
            restart = config_params['Integrated model']['Restart']
            if config_params['Integrated model']['Restart after iteration'] is None:
                restart_iteration = None
            else:
                restart_iteration = config_params['Integrated model']['Restart after iteration']
                logging.info(_("Restarting from iteration : {i}").format(i = restart_iteration))

    # Ensure both LEAP and WEAP are open
    leap = win32.Dispatch('LEAP.LEAPApplication') # will open Freedonia
    runfrom_app = "LEAP"
    leap.Visible = True
    weap = win32.Dispatch('WEAP.WEAPApplication') # will open last area
    weap.Visible = True
    weap.Verbose = 0
    other_app = "WEAP"
    wait_apps(weap, leap)

    if not leap or not weap:
        leap.CloseProgressBar()
        msg = _('WAVE integration: Cannot start LEAP and WEAP. Exiting...')
        logging.error(msg)
        sys.exit(msg)
    
    if runfrom_app == "LEAP" :
        runfrom_app_obj = leap
        other_app_obj = weap
    elif runfrom_app == "WEAP" :
        runfrom_app_obj = weap
        other_app_obj = leap


    # Bring LEAP to front to enable showing progress bar to increase chances of showing progress bar
    shell = win32.Dispatch("WScript.Shell")
    shell.AppActivate("LEAP: ")

    # Check whether AMES is being run
    using_ames = 'AMES' in config_params.keys()

    procedure_title = _('WEAP-LEAP Integration Procedure')
    msg = _('Initiating integration procedure...')

    shell.AppActivate("LEAP: ")
    leap.ShowProgressBar(procedure_title, msg)

    logging.info(_('Convergence threshold: {t} ').format(t = tolerance))
    logging.info(_('Maximum number of iterations: {i} ').format(i = max_iterations))

    if using_ames:
        # get Julia install location path
        juliapath = get_julia_path(shell)
        if juliapath == None:
            leap.CloseProgressBar()
            msg = _('Could not locate the Julia executable. Try adding the path to the executable to the Windows PATH environment variable.')
            logging.error(msg)
            sys.exit(msg)
        # Get AMES models folder path and create it if it doesn't exist
        amesmodelspath = os.path.normpath(os.path.join(leap.ActiveArea.Directory, "..\\..", config_params['AMES']['Folder']))
        if not os.path.exists(amesmodelspath):
            os.makedirs(amesmodelspath)

    # Get path for storing Excel files and create it if it doesn't exist
    hydroexcelpath = os.path.normpath(os.path.join(leap.ActiveArea.Directory, "..\\..", config_params['LEAP']['Folder']))
    if not os.path.exists(hydroexcelpath):
        os.makedirs(hydroexcelpath)

    weap.ActiveArea = config_params['WEAP']['Area']
    wait_apps(weap, leap)
    leap.ActiveArea = config_params['LEAP']['Area']
    wait_apps(leap, weap)
    
    # Clear any filters that might have been applied
    weap.Filter = ""

    leap_ts_info = get_leap_timeslice_info(leap, config_params['LEAP']['Months'])
    leap_region_ids = get_leap_region_ids(leap)
    leap_scenario_ids = get_leap_scenario_ids(leap)

    # open correct leap area and select scenarios and years to be calculated
    title = _('Open LEAP Area')
    msg1 = _('Please open the WAVE model (area) in LEAP (the same as defined in config.yml) and select the scenarios and years you would like to run.')
    msg2 = _('NOTE: LEAP settings determine calculated scenarios. Scenario selection in WEAP will be overwritten.')
    print('{t}:\n• {m1}\n •{m2}'.format(t = title, m1 = msg1, m2=msg2), flush = True)
    
    #------------------------------------------------------------------------------------------------------------------------
    #
    # Validate LEAP and WEAP areas
    #
    #------------------------------------------------------------------------------------------------------------------------
    msg = _('Validating WEAP and LEAP areas')
    leap.ShowProgressBar(procedure_title, msg)
    leap.SetProgressBar(5)

    logging.info(_('This simulation links the following WEAP and LEAP models'))
    logging.info(_('WEAP area {w} ').format(w = config_params['WEAP']['Area']))
    logging.info(_('WEAP area {l} ').format(l = config_params['LEAP']['Area']))
    
    SeasonalValue_expression = (
                    "SeasonalValue(January, MaxAvail_Jan, February, MaxAvail_Feb, March, MaxAvail_Mar, "
                    "April, MaxAvail_Apr, May, MaxAvail_May, June, MaxAvail_Jun, July, MaxAvail_Jul, "
                    "August, MaxAvail_Aug, September, MaxAvail_Sep, October, MaxAvail_Oct, "
                    "November, MaxAvail_Nov, December, MaxAvail_Dec)")         
    

    # validate branches
    logging.info(_('Validating branches in WEAP and LEAP'))
    for aep in config_params:
        if (aep == 'WEAP' or aep == "LEAP"):
            for key in config_params[aep]['Branches']:
                if aep== 'WEAP' :
                    check_branch_var(weap, config_params[aep]['Branches'][key]['path'], config_params[aep]['Branches'][key]['variable'], config_params[aep]['Branches'][key]['unit'])
                elif aep== 'LEAP' :
                    check_branch_var(leap, config_params[aep]['Branches'][key]['path'], config_params[aep]['Branches'][key]['variable'], config_params[aep]['Branches'][key]['unit'])

    # validate regions
    logging.info(_('Running the model for regions:'))
    calculated_leap_regions = config_params['LEAP']['Regions']
    for r in calculated_leap_regions :
        logging.info('\t' + r)
        check_region(leap, r)

    # validate hydropower plants in LEAP
    logging.info(_('Including LEAP hydropower plants:'))
    for b, entry in config_params['LEAP']['Hydropower_plants']['plants'].items() :
        logging.info('\t' + b)
        check_branch_var(leap, entry['leap_path'], "Maximum Availability", "Percent")

    # validate hydropower reservoirs in WEAP
    logging.info(_('Including WEAP hydropower reservoirs:'))
    for b, entry in config_params['WEAP']['Hydropower_plants']['dams'].items() :
        logging.info('\t' + b)
        check_branch_var(weap, entry['weap_path'], "Hydropower Generation", "GJ")
    
    #Validate Favorite chart with Energy Generation results exists in LEAP Area
    logging.info(_('Checking favorites for necessary chart...'))
    if leap.Favorites.Exists("9 HPP Energy Generation"):
        logging.info(_('LEAP Favorite chart for Energy Generation for all HPPs and Scenarios does exist.'))
    else:
        msg = _('LEAP Favorite chart for Energy Generation for all HPPs and Scenarios does not exist. Exiting...').format(a = runfrom_app)
        logging.error(msg)
        sys.exit(msg)


    #------------------------------------------------------------------------------------------------------------------------
    #
    # Find the scenarios being calculated
    #
    #------------------------------------------------------------------------------------------------------------------------
    # Logic in this section:
    #   1) Look at all scenarios in runfrom_app for which results are shown;
    #   2) Try to find corresponding scenarios in other_app, looking for exact name matches and checking predefined_mappings;
    #   3) Calculate:
    #       a) Scenarios from 1 with a corresponding scenario from 2;
    #       b) Corresponding scenarios from 2;
    #   4) Disable calculations for all other scenarios.
    msg = _('Identifying scenarios to calculate')
    leap.ShowProgressBar(procedure_title, msg)
    leap.SetProgressBar(10)

    scenarios_map = dict()
    # Disable all scenario calculations in other app - calculations will be turned on for scenarios corresponding to calculated scenarios in runfrom_app
    disable_all_scenario_calcs(other_app_obj)

    # Map scenarios by name first, then look in predefined_mappings if an exact name match isn't found
    at_least_1_calculated = False  # Indicates whether results are shown for at least one scenario in runfrom_app
    for s in runfrom_app_obj.Scenarios :
        if s.name != "Current Accounts" and s.ResultsShown == True :
            at_least_1_calculated = True
            if other_app_obj.Scenarios.Exists(s.Name) :
                scenarios_map.update({s.name : s.name})
            else: # look for scenario name in predefined mapping
                if runfrom_app == "LEAP":
                    if s.Name in scenarios['predefined scenarios'].keys():
                        scenarios_map.update({s.name: scenarios['predefined scenarios'][s.Name]})
                elif runfrom_app == "WEAP":
                    corr_leap_scenario_predef = [i for i in scenarios['predefined scenarios'] if scenarios['predefined scenarios'][i] == s.name]
                    if corr_leap_scenario_predef:
                        scenarios_map.update({corr_leap_scenario_predef[0] : s.name})
            if runfrom_app == "LEAP" :
                if s.Name in scenarios_map.keys():
                    other_app_obj.Scenarios(scenarios_map[s.Name]).ResultsShown = True
            elif runfrom_app == "WEAP" :
                corr_leap_scenario = [i for i in scenarios_map if scenarios_map[i] == s.Name]
                if corr_leap_scenario:
                    other_app_obj.Scenarios(corr_leap_scenario[0]).ResultsShown = True


    if not at_least_1_calculated :
        leap.CloseProgressBar()
        msg = _('At least one scenario must be calculated in the active {a} area. Exiting...').format(a = runfrom_app)
        logging.error(msg)
        sys.exit(msg)
    elif len(scenarios_map)== 0:
        leap.CloseProgressBar()
        msg = _('Could not find scenarios in the active {a2} area corresponding to the scenarios calculated in the active {a1} area. Exiting...').format(a1 = runfrom_app, a2 = other_app)
        logging.error(msg)
        sys.exit(msg)

    # Populate leap_scenarios and weap_scenarios
    if runfrom_app == "LEAP" or runfrom_app == "WEAP":
        leap_scenarios = list(scenarios_map.keys())
        weap_scenarios = list(scenarios_map.values())
    else :
        leap.CloseProgressBar()
        msg = _('Unsupported application: "{a}". Exiting...').format(a = runfrom_app)
        logging.error(msg)
        sys.exit(msg)

    msg1 = _('Calculating the following scenarios:')
    logging.info(msg1)

    for k in scenarios_map.keys():
        msg2 = '{l} (LEAP) ←→ {w} (WEAP)'.format(l = k, w = scenarios_map[k])
        logging.info('\t' + msg2)
        msg = " ".join([msg1,msg2])
        leap.ShowProgressBar(procedure_title, msg)
        leap.SetProgressBar(10)

    # get calculated years in leap
    leap_calc_years = get_leap_calc_years(leap)

    # Align LEAP and WEAP End-years
    weap.EndYear = leap_calc_years[-1]


    # if not restarting, clear hydropower reservoir energy demand from WEAP scenarios
    if restart is None:
        # Clearing hydropower reservoir energy demand from WEAP scenarios 
        logging.info(_('Clearing hydropower reservoir energy demand from WEAP scenarios to avoid forcing model with results from past integration runs.'))
        weap_hydro_branches = config_params['WEAP']['Hydropower_plants']['dams'].keys()
        for s in weap_scenarios:
            weap.ActiveScenario = s
            for wb in weap_hydro_branches:
                weap_path = config_params['WEAP']['Hydropower_plants']['dams'][wb]['weap_path']
                if not 'Run of River' in weap_path:
                    try:
                        weap.Branch(weap_path).Variable('Energy Demand').Expression = ""
                    except AttributeError as e:
                        msg = _('For branch "{b}" encountered the following error: {e}').format(b = weap_path, e = str(e))
                        logging.warning(msg)
    # check that Maximum Avaiability variable in LEAP points to monthly availability variables
    else : 
        logging.info(_('RESTART: Ensuring "Maximum Availability"-variable in LEAP points to user variables containing monthly estimates from WEAP.'))
        show_light_leap_view(leap)
        begin_leap_bulk_update(leap)
        weap_hydro_branches = config_params['WEAP']['Hydropower_plants']['dams'].keys()
        for i in range(0, len(weap_scenarios)):
            for wb in weap_hydro_branches:
                weap_hpp = weap.Branches(config_params['WEAP']['Hydropower_plants']['dams'][wb]['weap_path'])
                # It is possible that the plant does not appear in this scenario
                if weap_hpp is None: continue
                    # Now iterate over leap HPPs again and add capacity
                leap_hpps = config_params['WEAP']['Hydropower_plants']['dams'][wb]['leap_hpps'] 
                for lb in leap_hpps: # there might be multiple corresponding to this WEAP HPP
                    leap_path = config_params['LEAP']['Hydropower_plants']['plants'][lb]['leap_path']
                    leap_region = config_params['LEAP']['Hydropower_plants']['plants'][lb]['leap_region']
                    # Region and scenario are passed to ExpressionRS, so LEAP's active region isn't changed (slow in a large area)

                    # If non-optimized run, only check "Exogeneous capacity". If equal zero, don't bother checking expression
                    if leap.Branches(leap_path).Variable("Minimum Capacity") is None:
                        if leap.Branches(leap_path).Variable("Exogenous Capacity").ExpressionRS(leap_region, leap_scenarios[i]) == "0": continue

                    if leap.Branches(leap_path).Variable("Maximum Availability").ExpressionRS(leap_region, leap_scenarios[i]) != SeasonalValue_expression :
                        logging.info(_('Scenario {s}').format(s=leap_scenarios[i]))
                        msg = _('Maximum availability in LEAP branch {l} is not set to SeasonalValue-()-function, this does not appear to be a restart. Exiting...').format(l =lb)
                        leap.CloseProgressBar()
                        logging.error(msg)
                        sys.exit(msg)
        end_leap_bulk_update(leap)

    # Initial AMES run, to provide macroeconomic variables to LEAP
    if using_ames:
        for s in leap_scenarios:
            logging.info(_('Running AMES for scenario: {s}').format(s = s))
            for r, rinfo in config_params['AMES']['Regions'].items():
                logging.info('\t' + _('Region: {r}').format(r = r))
                if rinfo['use_existing_input_files']:
                    i_flag = "-i"
                else:
                    i_flag = ""
                amesdir = os.path.join(amesmodelspath,  rinfo['directory_name'], rinfo['script'])
                exec_string = juliapath + " \"" + amesdir + "\" \"" + s + "\" " + i_flag + " -c -p -v -y " + str(leap_calc_years[-1])
                logging.info('\t' + _('Executing: {e}').format(e = exec_string))
                errorcode= os.system(exec_string)
                if errorcode != 0:
                    leap.CloseProgressBar()
                    msg = _('AMES exited with an error')
                    logging.error(msg)
                    sys.exit(msg)

    #------------------------------------------------------------------------------------------------------------------------
    #
    # Start iterations
    #
    #------------------------------------------------------------------------------------------------------------------------
    if restart :
        completed_iterations = restart_iteration
        logging.info(_("Restarting from iteration : {i}").format(i = completed_iterations))
    else :
        completed_iterations = 0
    results_converged = False
    
    # This only needs to be evaluated once
    weap_pump_var = ":" + config_params['WEAP']['Water pumping']['variable'] + "[" + config_params['WEAP']['Water pumping']['unit'] + "]"

    # Initialize target results for convergence checks during iterative calculations, by scenario
    target_leap_results = list(config_params['LEAP']['Hydropower_plants']['plants'].keys())
    target_weap_results = list(config_params['WEAP']['Hydropower_plants']['dams'].keys())
    if using_ames:
        target_ames_results = config_params['AMES']['LEAP']['target_variables']

    # Unless the config file specifies otherwise, add a before scenario script that kills all Excel processes for the whole run. This can help avoid errors when calculating multiple scenarios.
    # It is set once here and cleared once after the last iteration, never between a LEAP calculation and the export of its results.
    if config_params['LEAP']['Custom before scenario script'] == "True":
        logging.info("Using LEAP area's pre-existing before scenario script. Note: it's advisable to integrate contents of kill_excel.vbs into this script.")
    elif leap_has_area_settings(leap):
        # LEAP 2027 and later: changing the before scenario script marks all results out of date, which made LEAP calculate every
        # scenario twice per iteration and would leave the final results out of date. Leave the area's setting as it is.
        logging.info("LEAP 2027 or later: leaving the area's before scenario script as it is (changing it marks results out of date). Excel is closed before each LEAP calculation instead.")
    else:
        if get_leap_beforescenariocalc(leap) != "":
            leap.CloseProgressBar()
            msg = "LEAP area has a before scenario script; this is incompatible with integration procedure unless 'Custom before scenario script' is set to True in config.yml."
            logging.error(msg)
            sys.exit(msg)

        set_leap_beforescenariocalc(leap, os.path.join(os.getcwd(), "kill_excel.vbs"))
        global leap_beforescenariocalc_set
        leap_beforescenariocalc_set = True
        atexit.register(clear_leap_beforescenariocalc, leap)  # Clear it however the run ends (normally, by error or by sys.exit)

    while completed_iterations <= max_iterations :
        logging.info(_("Completed iterations: {i}").format(i = completed_iterations))
        #------------------------------------------------------------------------------------------------------------------------
        # Push demographic and macroeconomic key assumptions from LEAP to WEAP
        #------------------------------------------------------------------------------------------------------------------------
        # dont bother pushing demographic and macroeconomic info again, unless AMES is running and they are getting updated
        if not using_ames and completed_iterations >= (restart_iteration-1 if restart else 1):
            logging.info(_("This is not a first iteration and AMES is not being used, skipping moving demographic and macroeconomic assumptions from LEAP to WEAP as they have not changed."))
        else :
            msg = _('Moving demographic and macroeconomic assumptions from LEAP to WEAP (iteration {i})').format(i = completed_iterations+1)
            leap.ShowProgressBar(procedure_title, "".join(msg))
            leap.SetProgressBar(20)
            # Values from LEAP base year to end year are embedded in WEAP Interp expressions
            count = 0
            logging.info(_('Pushing demographic and macroeconomic drivers from LEAP to WEAP'))
            for k in config_params['WEAP']['Branches'].keys():
                logging.info('\t' + k)
                leap_path = config_params['LEAP']['Branches'][config_params['WEAP']['Branches'][k]['leap_branch']]['path']
                leap_variable = config_params['LEAP']['Branches'][config_params['WEAP']['Branches'][k]['leap_branch']]['variable']
                leap_region = config_params['WEAP']['Branches'][k]['leap_region']
                if config_params['WEAP']['Branches'][k]['leap_branch'] == 'Population':
                    unit_multiplier = 1
                elif config_params['WEAP']['Branches'][k]['leap_branch'] == 'GDP':
                    unit_multiplier = 1e-9
                elif config_params['WEAP']['Branches'][k]['leap_branch'] == 'Industrial_VA_fraction':
                    unit_multiplier = 100
                else:
                    leap.CloseProgressBar()
                    msg = _('Unit multiplier for variable "{v}" is unknown. Exiting...').format(v = leap_variable)
                    logging.error(msg)
                    sys.exit(msg)
                add_leap_data_to_weap_interp(weap, leap, weap_scenarios, leap_scenarios, config_params['WEAP']['Branches'][k]['path'], config_params['WEAP']['Branches'][k]['variable'],  leap_path, leap_variable, leap_region, unit_multiplier, LIST_SEPARATOR)

                count += 1
            
            logging.info(_('Pushed {n} variable(s) to WEAP').format(n = count))
            
        #------------------------------------------------------------------------------------------------------------------------
        # Calculate WEAP
        #------------------------------------------------------------------------------------------------------------------------
        msg = _('Calculating WEAP (iteration {i})').format(i = completed_iterations+1)
        leap.ShowProgressBar(procedure_title, msg)
        leap.SetProgressBar(30)

        logging.info(_('Calculating WEAP (iteration {i})').format(i = completed_iterations + 1))
        weap.Calculate(0, 0, False, False, int(os.cpu_count() / 2)) # Only calculate what needs calculation; use parallel calculations with NumWorkers = 1/2 # of logical processors
        while weap.IsCalculating :
           leap.Sleep(1000)

        all_weap_scenarios_calculated = True  # Indicates whether all scenarios in weap_scenarios successfully calculated

        for s in weap_scenarios:
            if weap.Scenarios(s).NeedsCalculation:
                all_weap_scenarios_calculated = False
                break

        if not all_weap_scenarios_calculated:
            logging.info(('Some WEAP scenarios did not calculate successfully. Recalculating all scenarios...'))
            weap.Calculate(0, 0, True, False, int(os.cpu_count() / 2)) # Force calculation of all scenarios; use parallel calculations with NumWorkers = 1/2 # of logical processors
            while weap.IsCalculating :
                leap.Sleep(1000)

            all_weap_scenarios_calculated = True

            for s in weap_scenarios:
                if weap.Scenarios(s).NeedsCalculation:
                    all_weap_scenarios_calculated = False
                    break
            
            if not all_weap_scenarios_calculated:
                leap.CloseProgressBar()
                msg = "Could not get all WEAP scenarios to calculate despite running calculations twice. Exiting..."
                logging.error(msg)
                sys.exit(msg)

        logging.info(('Finished calculating WEAP. Moving hydropower maximum availabilities from WEAP to LEAP....'))

        # Hold LEAP's screen refreshes while availabilities and water pumping are written; ended before LEAP calculates
        show_light_leap_view(leap)
        begin_leap_bulk_update(leap)

        #------------------------------------------------------------------------------------------------------------------------
        # Move hydropower availability information from WEAP to LEAP.
        #------------------------------------------------------------------------------------------------------------------------
        # Availability information saved to Excel files specific to WEAP branches and LEAP scenarios.
        #   Note: Excel used since LEAP's performance is extremely poor when reading from text files.
        msg = _('Moving hydropower availability from WEAP to LEAP (iteration {i})').format(i = completed_iterations+1)
        leap.ShowProgressBar(procedure_title, msg)
        leap.SetProgressBar(40)
        
        weap_hydro_branches = config_params['WEAP']['Hydropower_plants']['dams'].keys()
        # Initialize the nested dictionary to store results if this is the first iteration (else old generation potentials will be referenced)
        if restart is None:
            if completed_iterations == 0 :
                weap_branch_generation_potential = {}
        else:
            if completed_iterations == restart_iteration:
                weap_branch_generation_potential = {}
    
        for i in range(0, len(weap_scenarios)):
            logging.info(_('WEAP scenario: {s}').format(s = weap_scenarios[i]))
            leap_scenario_id = leap_scenario_ids[leap_scenarios[i]]
            scenario = weap_scenarios[i]
            # Make sure we are in the correct scenario
            leap.ActiveScenario = leap_scenario_id
            leap_base_year = leap.BaseYear
            leap_end_year = leap.EndYear
        
            # Add nested dictionary to store weap_branch_generation_potential for this scenario branch 
            if scenario not in weap_branch_generation_potential:
                weap_branch_generation_potential[scenario] = {}

            for wb in weap_hydro_branches:
                logging.info('\t' + _('WEAP hydropower reservoir: {r}').format(r = wb))
                weap_hpp = weap.Branches(config_params['WEAP']['Hydropower_plants']['dams'][wb]['weap_path'])
                # It is possible that the plant does not appear in this scenario
                if weap_hpp is None: continue
                #add nested dictionary to store weap_branch_generation_potential for this weap branch
                if wb not in (weap_branch_generation_potential[scenario]):
                    weap_branch_generation_potential[scenario][wb] = {}
                # check unit in weap
                weap_unit= weap_hpp.Variables('Hydropower Generation').Unit
                if not weap_unit == 'GJ':
                    leap.CloseProgressBar()
                    msg = _('Energy Generation in WEAP has to be in Gigajoules. Exiting...')
                    logging.error(msg)
                    sys.exit(msg)

                #  pull weap values from weap baseyear to endyear,and remove first item)
                weap_hpp_gen = weap_hpp.Variables('Hydropower Generation').ResultValues(weap.BaseYear, weap.EndYear, weap_scenarios[i])[1:]
                if not len(weap_hpp_gen)%12 == 0:
                    leap.CloseProgressBar()
                    msg = _('Energy generation in WEAP is not monthly or not available for every simulation month. Exiting...')
                    logging.error(msg)
                    sys.exit(msg)

                y_range = range(weap.BaseYear, weap.EndYear+1)
                weap_branch_generation_potential[scenario][wb] = [0, ] * len(y_range) * 12 # empty vector of len number of years x months per year
                yi=0   
                for y in y_range:
                    # ------- Begin extra debug logging ------------------------------------------------------------------------------------------------------#
                    #logging.info(_('Year: {y}').format(y = y))
                    # ------- End extra debug logging ------------------------------------------------------------------------------------------------------#
                    leap_capacity_year = y
                    if leap_base_year > y :
                        leap_capacity_year = leap_base_year
                    if leap_end_year < y :
                        leap_capacity_year = leap_end_year
                    weap_branch_capacity = 0  # Capacity in LEAP corresponding to WEAP branch [MW]
                    leap_hpps = config_params['WEAP']['Hydropower_plants']['dams'][wb]['leap_hpps'] 
                    for lb in leap_hpps: # there might be multiple corresponding to this WEAP HPP
                        leap_path = config_params['LEAP']['Hydropower_plants']['plants'][lb]['leap_path']
                        #logging.info(_('Max Avail calculated for: {y}').format(y = leap_path))
                        leap_region = config_params['LEAP']['Hydropower_plants']['plants'][lb]['leap_region']
                        leap_region_id = leap_region_ids[leap_region]
                        # TODO: Find the unit using Variable.DataUnitID, convert using Unit.ConversionFactor; set a target unit and store its conversion factor
                        # Can't specify unit when querying data variables, but unit for Exogenous Capacity is MW
                        # Find capacity for that branch and year
                        # Check whether branch "Minimum Capacity" exists (only available in optimized scenarios). Use exogenous capacity when not available
                        if leap.Branches(leap_path).Variable("Minimum Capacity") is not None:
                            leap_exog_capacity = leap.Branches(leap_path).Variable("Exogenous Capacity").ValueR(leap_region_id, leap_capacity_year, "", "")
                            leap_minimum_capacity = leap.Branches(leap_path).Variable("Minimum Capacity").ValueR(leap_region_id, leap_capacity_year, "", "")
                            weap_branch_capacity += max(leap_exog_capacity, leap_minimum_capacity)
                        else:
                            leap_exog_capacity = leap.Branches(leap_path).Variable("Exogenous Capacity").ValueR(leap_region_id, leap_capacity_year, "", "")
                            weap_branch_capacity +=leap_exog_capacity 
                        # ------- Begin extra debug logging ------------------------------------------------------------------------------------------------------#
                        #logging.info(_('{year} WEAP branch capacity for {hpp}: {y} MW').format(year=y, hpp=lb, y = weap_branch_capacity))    
                        # ------- End extra debug logging --------------------------------------------------------------------------------------------------------#        

                    # Calculate monthly generation potential for this scenario and store for future iterations (units MWh)
                    # Note : should be made flexible to different time slice set up on the LEAP side at some point - at the moment expects monthly timeslices
                    for r in range(1,12+1):
                        #logging.info(_('WEAP branch capacity across cascade: {y}').format(y = weap_branch_capacity))     
                        if weap_branch_capacity > 0 :
                            weap_branch_generation_potential[scenario][wb][yi] = weap_branch_capacity * monthrange(y, r)[1] * 24
                            yi = yi+1
                        else: 
                            weap_branch_generation_potential[scenario][wb][yi] = 0.000001 #set to very small number to avoid divison by 0 error
                            yi = yi+1

                #Dont bother writing Maximum Availability if capacity is 0 in all years
                if sum(weap_branch_generation_potential[scenario][wb]) == 0: 
                    logging.info(_('WEAP branch {s} has generation potential 0. Not writing maximimum availabilities').format(s = wb)) 
                    continue
                
                # Now iterate over leap HPPs again and add capacity
                for lb in leap_hpps: # there might be multiple corresponding to this WEAP HPP
                    leap_path = config_params['LEAP']['Hydropower_plants']['plants'][lb]['leap_path']
                    leap_region = config_params['LEAP']['Hydropower_plants']['plants'][lb]['leap_region']
                    leap_region_id = leap_region_ids[leap_region]

                    # Region and scenario are passed to ExpressionRS, so LEAP's active region isn't changed (slow in a large area)

                    if leap.Branches(leap_path).Variable("Minimum Capacity") is None:
                        if leap.Branches(leap_path).Variable("Exogenous Capacity").ExpressionRS(leap_region, leap_scenarios[i]) == "0": continue

                    # check that for this region and scenario HPP maximum availability points to monthly user variables of Maximum Availabilities
                    if restart is None:
                        if completed_iterations == 0 :
                            if leap.Branches(leap_path).Variable("Maximum Availability").ExpressionRS(leap_region, leap_scenarios[i]) != SeasonalValue_expression :
                                logging.info(('Updating "Maximum Availability"-variable for this power plant to use SeasonalValue()-function to point to user variables'))
                                set_leap_expression_rs(leap, leap.Branches(leap_path).Variable("Maximum Availability"), leap_region, leap_scenarios[i], SeasonalValue_expression)
                    #else :
                    #     if completed_iterations == restart_iteration:
                    #        if leap.Branches(leap_path).Variable("Maximum Availability").ExpressionRS(leap_region, leap_scenarios[i]) != SeasonalValue_expression :
                    #            logging.info(('Updating "Maximum Availability"-variable for this power plant to use SeasonalValue()-function to point to user variables'))
                    #            leap.Branches(leap_path).Variable("Maximum Availability").Expression = SeasonalValue_expression

                    # calculate maximum availability for each series of monthly values   
                    months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
                    years =  list(range(weap.BaseYear, weap.EndYear + 1))
                    for m in range(0, len(months)): 
                        # write values into monthly user variables for maximum availability
                        uservariable_this_month = "MaxAvail_" + months[m]

                        # Extract values for this particular month
                        weap_hpp_gen_this_month = list(weap_hpp_gen[m::12])
                        weap_branch_capacity_this_month = weap_branch_generation_potential[scenario][wb][m::12] # maximum generation at full utilization
                        # ------- Begin extra debug logging ------------------------------------------------------------------------------------------------------#
                        #logging.info(_('Month: {y}').format(y =  months[m])) 
                        #logging.info(_('WEAP branch actual generation [GJ]: {y}').format(y =  weap_hpp_gen_this_month)) 
                        #logging.info(_('WEAP branch generation potential at capacity [MWh]: {y}').format(y =  weap_branch_capacity_this_month))   
                        # ------- End extra debug logging --------------------------------------------------------------------------------------------------------#
                        
                        # dont bother writing maximum availabilities, if capacity in month m is 0 in every year
                        if sum(weap_branch_capacity_this_month)==0 : 
                            logging.info(_('Month {s} has generation potential 0. Not writing maximimum availabilities.').format(s = months[m])) 
                            continue

                        # calculate time series of maxiumum availabilities using element-wise division
                        # TODO: Find the unit using Variable.DataUnitID, convert using Unit.ConversionFactor; set a target unit and store its conversion factor
                        # Can't specify unit when querying data variables, but unit for Exogenous Capacity is MW
                        weap_max_avail_this_month = [round(hpp / 3.6 / capacity * 100, 1) for hpp, capacity in zip(weap_hpp_gen_this_month, weap_branch_capacity_this_month)]
                        # ------- Begin extra debug logging ------------------------------------------------------------------------------------------------------#
                        #logging.info(_('Maximum availability: {y}').format(y =  weap_max_avail_this_month)) 
                        # ------- End extra debug logging --------------------------------------------------------------------------------------------------------#

                        # Replace values less than 0.001 with 0, and values greater 100 with 100 using list comprehension
                        weap_max_avail_this_month = [0 if value < 0.001 else value for value in weap_max_avail_this_month]
                        weap_max_avail_this_month = [100 if value >100 else value for value in weap_max_avail_this_month]

                        # Set LEAP user variable to WEAP generation
                        set_leap_expression_rs(leap, leap.Branches(leap_path).Variable(uservariable_this_month), leap_region, leap_scenarios[i], "interp(" + ", ".join(f"{year}, {value}" for year, value in zip(years, weap_max_avail_this_month)) + ")")
                        # # Note: Would be more error proof with ExpressionRS(), and would avoid slow leap.ActiveRegion call, but ExpressionRS doesnt allow setting expression via the API
                        # # (LEAP 2027 allows it: set_leap_expression_rs uses ExpressionRS, and falls back to ActiveRegion + Expression in older versions)
        # END: Move hydropower availability information from WEAP to LEAP.

        #------------------------------------------------------------------------------------------------------------------------
        # Move pumping water requirements from WEAP to LEAP.
        #------------------------------------------------------------------------------------------------------------------------
        msg = _('Moving water pumping information from WEAP to LEAP (iteration {i})').format(i = completed_iterations+1)
        leap.ShowProgressBar(procedure_title, "".join(msg))
        leap.SetProgressBar(50)

        logging.info(_('Moving water pumping information from WEAP to LEAP'))
        
        for i in range(0, len(weap_scenarios)):
            logging.info('\t' + _('Scenario: {w} (WEAP)/{l} (LEAP)').format(w = weap_scenarios[i], l = leap_scenarios[i]))
            for weap_basin, leap_basin in config_params['WEAP']['Water pumping']['basin_map'].items():
                logging.info('\t' + _('{b} basin: Agriculture').format(b = leap_basin))
                leap_branch = "Demand\\Agriculture\\" + leap_basin + "\\Water demand"
                for wr, lr in config_params['WEAP']['Water pumping']['region_map'].items():
                    expr = "Interp("  # Expression that will be set in LEAP
                    for y in range(weap.BaseYear, weap.EndYear+1):
                        val = 0  # Value that will be written into expr for y
                        for wb in weap.Catchments.FilterByTag("Agriculture").FilterByTag(weap_basin):
                            if re.search(wr, wb.FullName) is None:
                                continue
                            val += weap.ResultValue("".join([wb.FullName, weap_pump_var]), y, 1, weap_scenarios[i], y, 12, 'Total')
                        expr = "".join([expr,str(y),LIST_SEPARATOR,str(val),LIST_SEPARATOR])
                    expr = "".join([expr[0:-1], ")"])
                    logging.info('\t\t' + _('Region: {r}').format(r = lr))
                    set_leap_expression_rs(leap, leap.Branches(leap_branch).Variables("Activity Level"), lr, leap_scenarios[i], expr)

                logging.info('\t' + _('{b} basin: Industrial and domestic').format(b = leap_basin))
                leap_branch = None
                for entry in config_params['LEAP']['Branches'].values():
                    if all(term in entry.get('path', '') for term in ["Industry", leap_basin, "Water Pumping"]):
                        leap_branch = entry['path']
                        break

                for wr, lr in config_params['WEAP']['Water pumping']['region_map'].items():
                    expr = "Interp("  # Expression that will be set in LEAP
                    for y in range(weap.BaseYear, weap.EndYear+1):
                        val = 0  # Value that will be written into expr for y
                        # Combine industrial and domestic
                        for wb in weap.DemandSites.FilterByTag("Industrial").FilterByTag(weap_basin):
                            if re.search(wr, wb.FullName) is None:
                                continue
                            val += weap.ResultValue("".join([wb.FullName, weap_pump_var]), y, 1, weap_scenarios[i], y, 12, 'Total')
                        for wb in weap.DemandSites.FilterByTag("Domestic").FilterByTag(weap_basin):
                            if re.search(wr, wb.FullName) is None:
                                continue
                            val += weap.ResultValue("".join([wb.FullName, weap_pump_var]), y, 1, weap_scenarios[i], y, 12, 'Total')
                        expr = "".join([expr,str(y),LIST_SEPARATOR,str(val),LIST_SEPARATOR])
                    expr = "".join([expr[0:-1], ")"])
                    logging.info('\t\t' + _('Region: {r}').format(r = lr))
                    set_leap_expression_rs(leap, leap.Branches(leap_branch).Variables("Activity Level"), lr, leap_scenarios[i], expr)
		# END: Move agricultural water requirements from WEAP to LEAP.

        #------------------------------------------------------------------------------------------------------------------------
        # Calculate LEAP
        #------------------------------------------------------------------------------------------------------------------------
        end_leap_bulk_update(leap)
        msg = _('Calculating LEAP area (iteration {i})').format(i = completed_iterations+1)
        leap.ShowProgressBar(procedure_title, msg)
        leap.SetProgressBar(50)

        logging.info(msg)
        kill_excel()

        # The before scenario script is handled before the iteration loop (not set at all in LEAP 2027 or later) and cleared after it.
        # Don't change it here: in LEAP 2027, changing it marks results out of date, and LEAP then recalculates everything when the
        # results favorite is opened.
        try:
            leap.Calculate(False)
        except TypeError:  # LEAP 2027 takes no argument (same meaning: only out-of-date results); pywin32 raises this before calling LEAP
            leap.Calculate()

        logging.info('Finished calculating LEAP.')

        # Ensure that areas are saved
        logging.info(_('Saving LEAP and WEAP areas'))
        leap.SaveArea()
        weap.SaveArea()
        logging.info(_('Saving versions for iteration {i}').format(i = completed_iterations + 1))
        version_comment = _('Iteration {i} - {u}').format(i = completed_iterations + 1, u = run_uuid)
        #leap.SaveVersion(version_comment, True) # Save results
        #weap.SaveVersion(version_comment, True) # Save results

        #------------------------------------------------------------------------------------------------------------------------
        # Store target results used in the convergence check
        #------------------------------------------------------------------------------------------------------------------------
        msg = _('Recording results and checking for convergence (iteration {i})').format(i = completed_iterations+1)
        leap.ShowProgressBar(procedure_title, msg)
        leap.SetProgressBar(80)
        
        this_iteration_leap_results = {}
        this_iteration_ames_results = {}
        this_iteration_weap_results = {}

        # Activate favorite
        #leap.ActiveView = "Results"
        leap.Favorites("9 HPP Energy Generation").Activate()
        leap.ActiveUnit ='Gigawatt-Hour'
        # Write results from favorite to excel
        leap_results_filepath = os.path.join(hydroexcelpath,f"LEAP_results_iteration_{completed_iterations+1}.csv")
        leap.ExportResultsCSV(leap_results_filepath)
        leap.ActiveView = "Analysis"

        # Read excel to dataframe
        with open(leap_results_filepath) as csv_file:
            csv_reader = csv.reader(csv_file, delimiter=',')
            # Search for header row
            for hdr in csv_reader:
                if hdr[0] == "Scenario":
                    header = hdr
                    break
            # Read the rest of the file into a DataFrame
            df = pd.DataFrame(csv_reader, columns=header)
            current_index = 0
            for sl in  leap_scenarios:
                this_iteration_leap_results[sl] = {}
                filtered_scenario = df[df.iloc[:, 0] == sl]
                sw = scenarios_map[sl]
                logging.info(_('Checking results for scenario: {w} (WEAP)/{l} (LEAP)').format(w = sw, l = sl))
            
                logging.info('\t' + _('Checking LEAP results...'))
                # Extract results for each hydropower plant
                for t in target_leap_results:
                    for y in leap_calc_years:
                        # Extract result for this hydropower plant and year
                        val = filtered_scenario.loc[:, filtered_scenario.columns.str.contains(t) & filtered_scenario.columns.str.contains(str(y))]
                        # Ensure all values are numeric, converting non-numeric ones to 0
                        val = val.apply(pd.to_numeric, errors='coerce').fillna(0)
                        if val is None:
                            logging.error(_('LEAP did not return a value for "{t}" in year {y} of scenario {s}').format(e = t, y = y, s = sl))

                        this_iteration_leap_results[sl][current_index] = val
                        current_index += 1


                if using_ames:
                    logging.info('\t' + _('Checking AMES results...'))
                    # Create an array of target AMES result values obtained in this iteration and stored in LEAP
                    ames_results_size = len(target_ames_results) * len(config_params['AMES']['Regions'].keys()) * len(leap_calc_years)
                    this_iteration_ames_results[sl] = np.empty(ames_results_size, dtype=object)
                    
                    current_index = 0
                    for e in target_ames_results:
                        leap_var = leap.Branches(config_params['LEAP']['Branches'][e]['path']).Variables(config_params['LEAP']['Branches'][e]['variable'])
                        for r in config_params['AMES']['Regions']:
                            leap_region_id = leap_region_ids[r]
                            leap.ActiveRegion = leap_region_id
                            for y in leap_calc_years:
                                val = leap_var.Value(y)
                                if val is None:
                                    logging.error(_('LEAP did not return a value for AMES result "{e}" in year {y} of scenario {s} for {r}').format(e = e, y = y, s = sl, r = r))
                                this_iteration_ames_results[sl][current_index] = val
                                current_index += 1

                logging.info('\t' + _('Checking WEAP results...'))
                # Create an array of target WEAP result values obtained in this iteration
                weap_results_size = len(target_weap_results) * (weap.EndYear - weap.BaseYear + 1)
                this_iteration_weap_results[sw] = np.empty(weap_results_size, dtype=object)
                
                current_index = 0
                weap_varname = ":" + config_params['WEAP']['Hydropower_plants']['convergence_check']['weap_variable']
                weap_unitname = "[" + config_params['WEAP']['Hydropower_plants']['convergence_check']['weap_unit'] + "]"
                for e in target_weap_results:
                    weap_pathvar = "".join([config_params['WEAP']['Hydropower_plants']['dams'][e]['weap_path'], weap_varname, weap_unitname])
                    for y in range(weap.BaseYear, weap.EndYear + 1):
                        val = weap.ResultValue(weap_pathvar, y, 1, sw, y, 12, 'Total')
                        if val is None:
                            logging.error(_('WEAP did not return a value for "{e}" in year {y} of scenario {s}').format(e = e, y = y, s = sw))
                        this_iteration_weap_results[sw][current_index] = val
                        current_index += 1
        del csv_file

        #------------------------------------------------------------------------------------------------------------------------
        # Check for convergence (after initial run)
        #------------------------------------------------------------------------------------------------------------------------
        
        if restart:
            threshold_for_convergence_check = restart_iteration
        else:
            threshold_for_convergence_check = 0
            
        # check whether this is not the first iteration in this particular run
        if completed_iterations > threshold_for_convergence_check:
            logging.info(_('Checking whether calculations converged...'))
            msg = _('Recording results and checking for convergence (iteration {i})').format(i = completed_iterations+1)
            leap.ShowProgressBar(procedure_title, msg)
            leap.SetProgressBar(95)

            for sl in leap_scenarios:
                sw = scenarios_map[sl]
                
                logging.info('\t' + _('Checking convergence for scenario: {w} (WEAP)/{l} (LEAP)').format(w = sw, l = sl))

                # Initialize results_converged to True; may be overwritten during following convergence checks
                # Show results for LEAP, WEAP, and AMES, even if a prior one failed
                results_converged = True
                
                # LEAP
                num = np.abs(np.array(list(this_iteration_leap_results[sl].values())) - np.array(list(last_iteration_leap_results[sl].values()))).ravel().ravel()
                # This formulation avoids divide by zero
                den = 0.5 * np.maximum(np.abs((np.array(list(this_iteration_leap_results[sl].values())) + np.array(list(last_iteration_leap_results[sl].values()))).ravel().ravel()), float_info.epsilon)
                test_value = np.sqrt(sum((num/den)**2)/len(den))
                if test_value > tolerance:
                    diff_loc = index_to_elements(np.argmax(num/den), target_leap_results, leap_calc_years)
                    logging.info('\t\t' + _('Difference exceeded tolerance for LEAP ({t:.2%} > {t0:.2%}); Maximum deviation for {e} in {y}').format(t = test_value, t0 = tolerance, e = diff_loc[0], y = diff_loc[1]))
                    results_converged = False
                
                # WEAP
                num = np.abs(this_iteration_weap_results[sw] - last_iteration_weap_results[sw])
                den = 0.5 * np.maximum(np.abs(this_iteration_weap_results[sw] + last_iteration_weap_results[sw]), float_info.epsilon)
                test_value = np.sqrt(sum((num/den)**2)/len(den))
                if test_value > tolerance:
                    diff_loc = index_to_elements(np.argmax(num/den), target_weap_results, list(range(weap.BaseYear, weap.EndYear+1)))
                    logging.info('\t\t' + _('Difference exceeded tolerance for WEAP ({t:.2%} > {t0:.2%}); Maximum deviation for {e} in {y}').format(t = test_value, t0 = tolerance, e = diff_loc[0], y = diff_loc[1]))
                    results_converged = False
                    
                # AMES
                if using_ames:
                    num = np.abs(this_iteration_ames_results[sl] - last_iteration_ames_results[sl])
                    den = 0.5 * np.maximum(np.abs(this_iteration_ames_results[sl] + last_iteration_ames_results[sl]), float_info.epsilon)
                    test_value = np.sqrt(sum((num/den)**2)/len(den))
                    if test_value > tolerance:
                        diff_loc = index_to_elements(np.argmax(num/den), target_ames_results, list(config_params['AMES']['Regions'].keys()), leap_calc_years)
                        logging.info('\t\t' + _('Difference exceeded tolerance for AMES ({t:.2%} > {t0:.2%}); Maximum deviation for {e} in {r} in {y}').format(t = test_value, t0 = tolerance, e = diff_loc[0], y = diff_loc[2], r = diff_loc[1]))
                        results_converged = False

                if results_converged:
                    msg = '\t\t' + _('All target WEAP and LEAP results converged to within the specified tolerance ({t:.2%}). No additional iterations of WEAP and LEAP calculations are needed for this scenario.').format(t = tolerance)
                    logging.info(msg)
                    # Remove this scenario from lists
                    del scenarios_map[sl]
                    del this_iteration_leap_results[sl]
                    if using_ames: del this_iteration_ames_results[sl]
                    del this_iteration_weap_results[sw]
                else:
                    logging.info('\t\t' + _('Results did not converge for scenario {s}.').format(s = sl))
        
            # Are any scenarios left?
            if len(scenarios_map) == 0:
                msg = _('All target WEAP and LEAP results converged to within the specified tolerance ({t}%) for all scenarios.').format(t = tolerance * 100)
                leap.ShowProgressBar(procedure_title, msg)
                leap.SetProgressBar(100)
                logging.info(msg)
                break # Break out of the iteration loop
            else:
                if completed_iterations < max_iterations:
                    logging.info(_('Results have not converged in at least one scenario. Iterating...'))
                else:
                    logging.info(_('Reached maximum number of iterations {m} without converging within tolerance {t}% for at least one scenario').format(m = max_iterations, t = tolerance * 100))
                    break # Break out of the iteration loop

        # Re-populate leap_scenarios and weap_scenarios
        leap_scenarios = list(scenarios_map.keys())
        weap_scenarios = list(scenarios_map.values())

        # Update information for next iteration
        last_iteration_leap_results = this_iteration_leap_results
        last_iteration_weap_results = this_iteration_weap_results
        if using_ames: last_iteration_ames_results = this_iteration_ames_results

        completed_iterations += 1
        
        # Reopen WEAP area to work around a bug that causes weap.Branches to return nothing
        reopen_weap_area(weap)

        #------------------------------------------------------------------------------------------------------------------------
        #
        # Pass LEAP hydropower generation to WEAP hydropower energy demand
        #
        #------------------------------------------------------------------------------------------------------------------------
        logging.info(_('Moving hydropower generation from LEAP to WEAP...'))

        for sl in leap_scenarios:
            sw = scenarios_map[sl]
            export_leap_hpp_to_weap(leap, weap, completed_iterations, sl, sw, config_params)

        #------------------------------------------------------------------------------------------------------------------------
        # Calculate AMES with new results from WEAP and LEAP
        #------------------------------------------------------------------------------------------------------------------------
        if using_ames:
            logging.info(_('Pushing WEAP results to AMES...'))
            for leap_scenario in leap_scenarios:
                weap_scenario = scenarios_map[leap_scenario]
                
                # create directory to store WEAP outputs
                fdirmain = amesmodelspath
                fdirweapoutput = os.path.join(fdirmain, "WEAP outputs")
                if not os.path.exists(fdirweapoutput):
                    os.mkdir(fdirweapoutput)
                    
                # export weap data
                dfcov, dfcovdmd, dfcrop, dfcropprice = get_weap_ag_results(fdirweapoutput, fdirmain, weap_scenario, weap, config_params, CSV_ROW_SKIP)
                
                logging.info(_('Processing for WEAP scenario: {s}').format(s = weap_scenario))
                for r, rinfo in config_params['AMES']['Regions'].items():  
                    # set file directories for WEAP to AMES
                    fdiramesinput = os.path.join(amesmodelspath, rinfo['directory_name'], "inputs")
                        
                    # process WEAP data for AMES
                    weap_to_ames_processing(weap_scenario, leap_scenario, config_params, r, rinfo['weap_region'], fdiramesinput, fdirweapoutput, dfcov, dfcovdmd, dfcrop, dfcropprice)

            # Run AMES
            for s in leap_scenarios:
                logging.info(_('Running AMES for scenario: {s}').format(s = s))
                for r, rinfo in config_params['AMES']['Regions'].items():
                    logging.info('\t' + _('Region: {r}').format(r = r))
                    if rinfo['use_existing_input_files']:
                        i_flag = "-i"
                    else:
                        i_flag = ""
                    amesdir = os.path.join(amesmodelspath,  rinfo['directory_name'], rinfo['script'])
                    exec_string = juliapath + " \"" + amesdir + "\" \"" + s + "\" " + i_flag + \
                                    " -c -p -w -v" + \
                                    " -y " + str(leap_calc_years[-1]) + \
                                    " -u \"" + version_comment + "\"" + \
                                    " -r " + str(completed_iterations) + \
                                    " --load-leap-first"
                    logging.info('\t' + _('Executing: {e}').format(e = exec_string))
                    errorcode= os.system(exec_string)
                    if errorcode != 0:
                        leap.CloseProgressBar()
                        msg = _('AMES exited with an error')
                        logging.error(msg)
                        sys.exit(msg)
    
    # Remove the before scenario script added for this run, so the area is saved without it
    clear_leap_beforescenariocalc(leap)

    msg = _('Completed WEAP-LEAP integration procedure')
    leap.ShowProgressBar(procedure_title, msg)
    leap.SetProgressBar(100)
    leap.CloseProgressBar()
    logging.info(msg)
    
    # This should not be needed, but being thorough
    weap.SaveArea()
    leap.SaveArea()
    
    tet = time.time()
    total_elapsed_time = tet - tst
    logging.info(_('Total elapsed time: {t}').format(t = hms_from_sec(total_elapsed_time)))

main_integration()
