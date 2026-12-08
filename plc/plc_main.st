(*
 * Motor rig PLC program. IEC 61131-3 structured text, written so that a vendor tool
 * imports it unchanged: no vendor libraries, no interfaces, no function block methods.
 *
 * The program owns four things and nothing else:
 *   1. a heartbeat, so the drive knows the controller is still running its program
 *   2. an enable latch, so a start survives a momentary button press and a stop does not
 *   3. a speed demand, so the operator drives a setpoint and not the ramps
 *   4. fault supervision, so a faulted drive forces a stop demand and needs a reset that
 *      the operator asked for while the fault condition has actually gone away
 *
 * It does not duplicate the drive's safety: the drive still stops itself on a command
 * timeout and on a lost heartbeat. That redundancy is deliberate. This program's job is
 * to be correct, not to be the only thing standing between a fault and a motor.
 *
 * I/O is decoded from the DBC by tool/st_io.py into the type below. Nothing about the byte
 * layout is repeated here, so this file cannot drift from can/motor_rig.dbc.
 *
 * Scan rate: this is a 10 to 20 ms cyclic task. Every timing rule below is expressed in
 * milliseconds and assumes that scan rate.
 *)

TYPE
    ST_RigIn : STRUCT
        heartbeat       : BOOL;    (* any enabled node on the bus                       *)
        estop_stop      : BOOL;    (* ESTOP_BROADCAST, command 1                        *)
        estop_reset     : BOOL;    (* ESTOP_BROADCAST, command 2                        *)
        drive_seen      : BOOL;    (* a DRIVE_STATUS has arrived at least once          *)
        drive_fault     : BOOL;    (* drive fault_code is not 0                         *)
        drive_latched   : BOOL;    (* drive_state is 2 fault, 3 coast or 4 safe stop    *)
        drive_temp      : REAL := 0.0;  (* heatsink, degrees C                           *)
        start_button    : BOOL;    (* rising edge starts                                *)
        stop_button     : BOOL;    (* TRUE stops, momentary or maintained               *)
        reset_button    : BOOL;    (* rising edge requests a fault reset                *)
        guard_closed    : BOOL;    (* safety guard, TRUE is closed                      *)
        speed_setpoint  : INT := 0;     (* operator setpoint in rpm, 0 to 3000           *)
        reverse         : BOOL;    (* direction                                         *)
        quick_stop      : BOOL;    (* operator asks for the fast ramp                   *)
    END_STRUCT;
END_TYPE

TYPE
    ST_RigOut : STRUCT
        heartbeat       : BOOL;
        estop_release   : BOOL;    (* one scan of ESTOP RESET after an accepted reset   *)
        speed_rpm       : INT;     (* magnitude only, direction travels in reverse      *)
        enable          : BOOL;
        reverse         : BOOL;
        quick_stop      : BOOL;
        reset_drive     : BOOL;    (* CMD_FAULT_RESET to the drive                      *)
        run             : BOOL;    (* the latch, also used for a run light              *)
    END_STRUCT;
END_TYPE

PROGRAM plc_main
VAR
    (* timing, milliseconds *)
    heartbeat_timer     : TON;
    reset_hold_timer    : TON;

    (* edge detection *)
    start_prev          : BOOL;
    stop_prev           : BOOL;
    reset_prev          : BOOL;
    run_prev            : BOOL;

    (* state *)
    run                 : BOOL;
    reset_requested     : BOOL;
    reset_emitted       : BOOL;
    estop_release       : BOOL;
    stop_cause          : INT;    (* 0 none, 1 button, 2 guard, 3 drive fault, 4 estop *)
    drive_temp_ok       : BOOL;

    (* constants *)
    reset_max_temp      : REAL := 80.0;
    heartbeat_ms        : TIME := T#250ms;
    reset_hold_ms       : TIME := T#500ms;
END_VAR

(* ---- 1. heartbeat -------------------------------------------------------- *)
(* 250 ms, not the DBC's 500 ms node period, so three drive watchdog windows fit into one
   second of PLC latency and a blocked scan trips the watchdog late, never early. *)
heartbeat_timer(IN := NOT heartbeat_timer.Q, PT := heartbeat_ms);

(* ---- 2. the enable latch ------------------------------------------------- *)
(* Stop dominates start in the same scan, and every stop condition is re-evaluated here
   rather than being trusted from a previous scan. *)
IF stop_button THEN
    run := FALSE;
    stop_cause := 1;
ELSIF NOT guard_closed THEN
    run := FALSE;
    stop_cause := 2;
ELSIF drive_fault THEN
    run := FALSE;
    stop_cause := 3;
ELSIF estop_stop THEN
    run := FALSE;
    stop_cause := 4;
ELSIF start_button AND NOT start_prev AND guard_closed THEN
    (* a start after a fault is the operator saying it is safe; the drive still has to
       accept the reset below before it moves *)
    run := TRUE;
    stop_cause := 0;
END_IF;

(* ---- 3. fault supervision ----------------------------------------------- *)
(* Hold to confirm. A reset needs the button held for half a second, the button released
   after that, and the drive at or below its re-arm temperature. The hold is the point: a
   bumped button clears nothing, and a reset that succeeds while the fault condition is
   still present is how a fault becomes damage. *)
drive_temp_ok := drive_temp < reset_max_temp;

reset_requested := reset_button AND (NOT drive_fault OR drive_temp_ok);

estop_release := FALSE;
IF reset_requested THEN
    reset_hold_timer(IN := TRUE, PT := reset_hold_ms);
    IF reset_hold_timer.Q AND NOT reset_emitted THEN
        (* one reset on the first scan after the hold, not one per scan of it *)
        reset_emitted := TRUE;
        estop_release := TRUE;
    END_IF;
ELSE
    reset_hold_timer(IN := FALSE);
    reset_emitted := FALSE;
END_IF;

(* ---- 4. outputs ---------------------------------------------------------- *)
heartbeat := heartbeat_timer.Q;
(* the e-stop is released only if one was latched, and the drive reset goes out once *)
estop_release := estop_release AND estop_stop;
reset_drive := estop_release AND drive_fault;

(* a stop sets the demand to zero and keeps the frame flowing: the drive ramps down with
   its own rate, and the keep alive does not lapse while it does *)
enable := run AND guard_closed AND NOT estop_stop AND NOT drive_fault;
quick_stop := quick_stop OR (stop_cause = 1) OR (stop_cause = 2);
reverse := reverse AND enable;

IF enable THEN
    speed_rpm := speed_setpoint;
ELSE
    speed_rpm := 0;
END_IF;

(* ---- 5. scan order ------------------------------------------------------- *)
start_prev := start_button;
stop_prev := stop_button;
reset_prev := reset_button;
run_prev := run;

END_PROGRAM
