// Inspection and bounded HFP service check for one owned phone.
// Service checks require normal OS authorization, pairing and fresh idle proof.
// Never discovers, pairs, dials or answers. Optional SCO checks require a
// separately authorized target configuration; no mode performs audio I/O.
// Build: xcrun clang -fobjc-arc -framework Foundation -framework IOBluetooth
//        -framework CoreBluetooth -framework AppKit -framework CoreAudio
//        -DTRANSPORT_DIAGNOSTIC_EMBEDDED
//        MacHandsFree.m MacTransportDiagnose.m -o mac-hfp-probe
#import <Foundation/Foundation.h>
#import <IOBluetooth/IOBluetooth.h>
#import <CoreBluetooth/CoreBluetooth.h>
#import <AppKit/AppKit.h>
#include <sys/stat.h>
#include <unistd.h>
#include <signal.h>

static volatile sig_atomic_t serviceCheckActive = 0;
static volatile sig_atomic_t stopRequested = 0;
extern int runTransportDiagnostic(int argc, const char *argv[]);

static void requestStop(int signalNumber) {
    (void)signalNumber;
    stopRequested = 1;
}

static void deadline(int signalNumber) {
    (void)signalNumber;
    if (serviceCheckActive) {
        const char result[] = "{\"status\":\"service_check_deadline\",\"cleanup_verified\":false,\"phone_control_commands\":0,\"audio_connection_requested\":false}\n";
        ssize_t written = write(STDOUT_FILENO, result, sizeof(result) - 1);
        (void)written;
        _exit(124);
    }
    const char result[] = "{\"status\":\"framework_timeout\",\"calls_placed\":0,\"audio_io_started\":false}\n";
    ssize_t written = write(STDOUT_FILENO, result, sizeof(result) - 1);
    (void)written;
    _exit(124);
}

static int emit(NSDictionary *value, int code) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:value options:0 error:nil];
    if (!data) return 2;
    fwrite(data.bytes, 1, data.length, stdout);
    fputc('\n', stdout);
    fflush(stdout);
    return code;
}

@interface BluetoothAccessCheck : NSObject <CBCentralManagerDelegate>
@property(nonatomic, strong) CBCentralManager *manager;
@property(nonatomic) BOOL finished;
@end

@interface HandsFreeServiceCheck : NSObject <IOBluetoothHandsFreeDeviceDelegate>
@property(nonatomic, strong) IOBluetoothHandsFreeDevice *session;
@property(nonatomic) BOOL connected;
@property(nonatomic) BOOL disconnected;
@property(nonatomic) BOOL failed;
@property(nonatomic) BOOL callObserved;
@property(nonatomic) BOOL unexpectedSCO;
@end

@implementation HandsFreeServiceCheck
- (void)handsFree:(IOBluetoothHandsFree *)device connected:(NSNumber *)status {
    if (device != self.session) return;
    self.connected = status.intValue == 0;
    self.failed = !self.connected;
    emit(@{@"event": @"hfp_service_result", @"connected": @(self.connected)}, 0);
}
- (void)handsFree:(IOBluetoothHandsFree *)device disconnected:(NSNumber *)status {
    if (device != self.session) return;
    self.disconnected = status.intValue == 0;
}
- (void)handsFree:(IOBluetoothHandsFreeDevice *)device isCallActive:(NSNumber *)active {
    if (device == self.session && active.intValue != 0) self.callObserved = YES;
}
- (void)handsFree:(IOBluetoothHandsFreeDevice *)device callSetupMode:(NSNumber *)mode {
    if (device == self.session && mode.intValue != 0) self.callObserved = YES;
}
- (void)handsFree:(IOBluetoothHandsFreeDevice *)device callHoldState:(NSNumber *)state {
    if (device == self.session && state.intValue != 0) self.callObserved = YES;
}
- (void)handsFree:(IOBluetoothHandsFreeDevice *)device incomingCallFrom:(NSString *)number {
    (void)number;
    if (device == self.session) self.callObserved = YES;
}
- (void)handsFree:(IOBluetoothHandsFree *)device scoConnectionOpened:(NSNumber *)status {
    if (device == self.session && status.intValue == 0) self.unexpectedSCO = YES;
}
@end

static BOOL freshIdleProof(NSDictionary *config) {
    id state = config[@"phone_call_state"];
    id checked = config[@"phone_idle_checked_at"];
    if (![state isKindOfClass:NSNumber.class] || ![checked isKindOfClass:NSNumber.class]
            || [state doubleValue] != 0) return NO;
    double age = NSDate.date.timeIntervalSince1970 - [checked doubleValue];
    return isfinite(age) && age >= 0 && age <= 5;
}

static int checkService(IOBluetoothDevice *target, NSDictionary *config) {
    if (!target.isPaired) return emit(@{@"status": @"pairing_required", @"connections_started": @NO}, 3);
    HandsFreeServiceCheck *check = [HandsFreeServiceCheck new];
    IOBluetoothHandsFreeDevice *session = [[IOBluetoothHandsFreeDevice alloc] initWithDevice:target delegate:check];
    if (!session) return emit(@{@"status": @"handsfree_unavailable", @"connections_started": @NO}, 3);
    if (session.isConnected || session.isSCOConnected)
        return emit(@{@"status": @"existing_session_preserved", @"connections_started": @NO}, 3);
    if (!freshIdleProof(config))
        return emit(@{@"status": @"fresh_phone_idle_check_required", @"connections_started": @NO}, 3);
    check.session = session;
    BOOL attempted = NO;
    BOOL exceptionSeen = NO;
    serviceCheckActive = 1;
    signal(SIGINT, requestStop);
    signal(SIGTERM, requestStop);
    alarm(30);
    @try {
        attempted = YES;
        [session connect];
        NSDate *end = [NSDate dateWithTimeIntervalSinceNow:15];
        while (!check.connected && !check.failed && !check.callObserved && !check.unexpectedSCO
                && !stopRequested && end.timeIntervalSinceNow > 0)
            [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.1]];
        if (check.connected) {
            NSDate *settle = [NSDate dateWithTimeIntervalSinceNow:1];
            while (!check.callObserved && !check.unexpectedSCO && !stopRequested && settle.timeIntervalSinceNow > 0)
                [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.1]];
        }
    } @catch (NSException *exception) {
        (void)exception;
        exceptionSeen = YES;
    } @finally {
        // Disconnect only the profile for which this process requested connect.
        // Never issues phone hangup or changes a pre-existing service session.
        if (attempted) {
            @try {
                [session disconnect];
                NSDate *end = [NSDate dateWithTimeIntervalSinceNow:5];
                while (!check.disconnected && end.timeIntervalSinceNow > 0)
                    [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.1]];
            } @catch (NSException *exception) {
                (void)exception;
                exceptionSeen = YES;
            }
        }
        session.delegate = nil;
        alarm(0);
    }
    BOOL success = check.connected && check.disconnected && !check.callObserved
        && !check.unexpectedSCO && !exceptionSeen && !stopRequested;
    return emit(@{@"status": success ? @"hfp_service_checked" : @"hfp_service_not_verified",
                  @"service_connected_observed": @(check.connected),
                  @"disconnect_callback_observed": @(check.disconnected),
                  @"call_observed": @(check.callObserved),
                  @"unexpected_sco_observed": @(check.unexpectedSCO),
                  @"exception_seen": @(exceptionSeen),
                  @"phone_control_commands": @0,
                  @"audio_connection_requested": @NO,
                  @"remote_call_verified": @NO}, success ? 0 : 3);
}

@implementation BluetoothAccessCheck
- (void)centralManagerDidUpdateState:(CBCentralManager *)manager {
    (void)manager;
    if (@available(macOS 10.15, *)) {
        CBManagerAuthorization authorization = CBManager.authorization;
        if (authorization == CBManagerAuthorizationAllowedAlways
                || authorization == CBManagerAuthorizationDenied
                || authorization == CBManagerAuthorizationRestricted) {
            NSString *status = authorization == CBManagerAuthorizationAllowedAlways ? @"allowed"
                : (authorization == CBManagerAuthorizationDenied ? @"denied" : @"restricted");
            emit(@{@"status": @"authorization_checked", @"bluetooth_authorization": status,
                   @"discovery_started": @NO, @"connections_started": @NO,
                   @"calls_placed": @0, @"audio_io_started": @NO}, 0);
            self.finished = YES;
        }
    }
}
@end

static int runProbe(int argc, const char *argv[]) {
    @autoreleasepool {
        if ((argc == 2 && strcmp(argv[1], "--parser-tests") == 0)
                || (argc == 3 && (strcmp(argv[1], "--query") == 0
                || strcmp(argv[1], "--sync") == 0 || strcmp(argv[1], "--reset-link") == 0
                || strcmp(argv[1], "--sync-verified-port") == 0 || strcmp(argv[1], "--check-protocol") == 0
                || strcmp(argv[1], "--check-native-service") == 0 || strcmp(argv[1], "--check-audio-link") == 0
                || strcmp(argv[1], "--check-incoming-audio-link") == 0)))
            return runTransportDiagnostic(argc, argv);
        if (argc == 2 && strcmp(argv[1], "--request-bluetooth-access") == 0) {
            // Request through the normal macOS permission prompt. Never approve it
            // programmatically, start discovery, connect a device or open audio.
            if (@available(macOS 10.15, *)) {
                BluetoothAccessCheck *check = [BluetoothAccessCheck new];
                emit(@{@"status": @"system_bluetooth_authorization_requested",
                       @"calls_placed": @0, @"audio_io_started": @NO}, 0);
                check.manager = [[CBCentralManager alloc] initWithDelegate:check queue:nil
                    options:@{CBCentralManagerOptionShowPowerAlertKey: @NO}];
                NSDate *end = [NSDate dateWithTimeIntervalSinceNow:120];
                while (!check.finished && end.timeIntervalSinceNow > 0)
                    [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.2]];
                if (!check.finished)
                    return emit(@{@"status": @"authorization_observation_expired",
                                  @"calls_placed": @0, @"audio_io_started": @NO}, 4);
                return CBManager.authorization == CBManagerAuthorizationAllowedAlways ? 0 : 3;
            }
            return emit(@{@"status": @"authorization_api_unavailable"}, 3);
        }
        if (argc == 2 && strcmp(argv[1], "--authorization") == 0) {
            NSString *authorization = @"unavailable";
            if (@available(macOS 10.15, *)) {
                switch (CBManager.authorization) {
                    case CBManagerAuthorizationNotDetermined: authorization = @"not_determined"; break;
                    case CBManagerAuthorizationRestricted: authorization = @"restricted"; break;
                    case CBManagerAuthorizationDenied: authorization = @"denied"; break;
                    case CBManagerAuthorizationAllowedAlways: authorization = @"allowed"; break;
                }
            }
            return emit(@{@"status": @"authorization_checked", @"bluetooth_authorization": authorization,
                          @"calls_placed": @0, @"audio_io_started": @NO}, 0);
        }
        BOOL serviceMode = argc == 3 && strcmp(argv[1], "--check-service") == 0;
        if (argc != 3 || (strcmp(argv[1], "--inspect") != 0 && !serviceMode))
            return emit(@{@"status": @"invalid_arguments"}, 2);
        struct stat attributes;
        if (lstat(argv[2], &attributes) != 0 || !S_ISREG(attributes.st_mode)
                || attributes.st_uid != getuid() || (attributes.st_mode & 077) != 0
                || attributes.st_size < 1 || attributes.st_size > 1024)
            return emit(@{@"status": @"private_target_file_required"}, 2);
        NSData *input = [NSData dataWithContentsOfFile:@(argv[2])];
        id config = input ? [NSJSONSerialization JSONObjectWithData:input options:0 error:nil] : nil;
        NSString *address = [config isKindOfClass:NSDictionary.class] ? config[@"target_address"] : nil;
        if (![address isKindOfClass:NSString.class]
                || [address rangeOfString:@"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$"
                                  options:NSRegularExpressionSearch].location == NSNotFound)
            return emit(@{@"status": @"invalid_target"}, 2);
        // Do not invoke IOBluetooth repeatedly while an OS decision is pending.
        if (@available(macOS 10.15, *)) {
            if (CBManager.authorization != CBManagerAuthorizationAllowedAlways)
                return emit(@{@"status": @"bluetooth_permission_required",
                              @"connections_started": @NO, @"phone_control_commands": @0,
                              @"audio_connection_requested": @NO}, 3);
        } else {
            return emit(@{@"status": @"authorization_api_unavailable"}, 3);
        }
        if (serviceMode && !freshIdleProof(config))
            return emit(@{@"status": @"fresh_phone_idle_check_required", @"connections_started": @NO}, 3);
        @try {
            signal(SIGALRM, deadline);
            alarm(12);
            emit(@{@"event": @"stage", @"stage": @"get_controller"}, 0);
            IOBluetoothHostController *host = IOBluetoothHostController.defaultController;
            emit(@{@"event": @"stage", @"stage": @"get_target_object"}, 0);
            IOBluetoothDevice *target = [IOBluetoothDevice deviceWithAddressString:address];
            if (!host || !target) return emit(@{@"status": @"bluetooth_unavailable"}, 3);
            if (serviceMode) return checkService(target, config);
            emit(@{@"event": @"stage", @"stage": @"read_power"}, 0);
            BOOL powered = host.powerState == 1;
            emit(@{@"event": @"stage", @"stage": @"read_pairing"}, 0);
            BOOL paired = target.isPaired;
            emit(@{@"event": @"stage", @"stage": @"read_connection"}, 0);
            BOOL connected = target.isConnected;
            // Do not request service information for an unpaired device.
            BOOL gateway = paired ? target.isHandsFreeAudioGateway : NO;
            alarm(0);
            return emit(@{
                @"status": @"inspected",
                @"mac_bluetooth_powered": @(powered),
                @"target_paired": @(paired),
                @"target_baseband_connected": @(connected),
                @"cached_hfp_gateway_service": @(gateway),
                @"handsfree_framework_available": @(NSClassFromString(@"IOBluetoothHandsFreeDevice") != nil),
                @"explicit_service_query_started": @NO,
                @"pairing_started": @NO,
                @"connections_started": @NO,
                @"calls_placed": @0,
                @"audio_io_started": @NO,
                @"remote_call_verified": @NO
            }, 0);
        } @catch (NSException *exception) {
            return emit(@{@"status": @"framework_error"}, 3);
        }
    }
}

@interface ApplicationProbeRunner : NSObject
@property(nonatomic) int argc;
@property(nonatomic) const char **argv;
@property(nonatomic) int result;
- (void)run;
@end

@implementation ApplicationProbeRunner
- (void)run {
    // A run-loop timer, rather than a dispatch-main block, permits nested
    // framework callbacks on the main queue while the bounded check waits.
    self.result = runProbe(self.argc, self.argv);
    [NSApp stop:nil];
    NSEvent *wake = [NSEvent otherEventWithType:NSEventTypeApplicationDefined
        location:NSZeroPoint modifierFlags:0 timestamp:0 windowNumber:0
        context:nil subtype:0 data1:0 data2:0];
    [NSApp postEvent:wake atStart:NO];
}
@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        // Use the normal application lifecycle when LaunchServices starts this
        // bundle. A permitted CLI and a running macOS app are different states.
        NSApplication *application = NSApplication.sharedApplication;
        [application setActivationPolicy:NSApplicationActivationPolicyAccessory];
        ApplicationProbeRunner *runner = [ApplicationProbeRunner new];
        runner.argc = argc;
        runner.argv = argv;
        runner.result = 2;
        [runner performSelector:@selector(run) withObject:nil afterDelay:0];
        [application run];
        return runner.result;
    }
}
