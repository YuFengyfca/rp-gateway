// Bounded diagnostics for one owned, paired phone. No call control or audio I/O.
// --check-audio-link requires explicit authorization; other modes never request SCO.
// --check-protocol sends only four fixed HFP initialization/status commands.
// CLI authorization belongs to its responsible host; it does not prove an
// independently launched app is authorized. Never approves OS permissions.
// Build with -fobjc-arc -framework AppKit -framework CoreBluetooth
// -framework IOBluetooth -framework CoreAudio. Target must be owner-only and regular.
#import <AppKit/AppKit.h>
#import <CoreBluetooth/CoreBluetooth.h>
#import <IOBluetooth/IOBluetooth.h>
#import <objc/runtime.h>
#import <CoreAudio/CoreAudio.h>
#include <signal.h>
#include <sys/stat.h>
#include <unistd.h>

static volatile sig_atomic_t audioLinkRequested = 0;

static int emit(NSDictionary *value, int result) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:value options:0 error:nil];
    if (!data) return 2;
    fwrite(data.bytes, 1, data.length, stdout);
    fputc('\n', stdout);
    fflush(stdout);
    return result;
}

static void deadline(int value) {
    (void)value;
    const char noAudio[] = "{\"status\":\"diagnostic_deadline\",\"cleanup_verified\":false,\"phone_commands\":0,\"audio_requested\":false}\n";
    const char audio[] = "{\"status\":\"diagnostic_deadline\",\"cleanup_verified\":false,\"phone_commands\":0,\"audio_requested\":true,\"audio_io_started\":false}\n";
    const char *output = audioLinkRequested ? audio : noAudio;
    size_t length = audioLinkRequested ? sizeof(audio) - 1 : sizeof(noAudio) - 1;
    ssize_t count = write(STDOUT_FILENO, output, length);
    (void)count;
    _exit(124);
}

static BOOL idle(NSDictionary *config) {
    id state = config[@"phone_call_state"];
    id date = config[@"phone_idle_checked_at"];
    if (![state isKindOfClass:NSNumber.class] || ![date isKindOfClass:NSNumber.class]
            || [state doubleValue] != 0) return NO;
    double age = NSDate.date.timeIntervalSince1970 - [date doubleValue];
    return isfinite(age) && age >= 0 && age <= 5;
}

static BluetoothRFCOMMChannelID verifiedGatewayPort(NSDictionary *config) {
    id port = config[@"phone_gateway_channel"];
    id checked = config[@"phone_gateway_checked_at"];
    double age = [checked isKindOfClass:NSNumber.class]
        ? NSDate.date.timeIntervalSince1970 - [checked doubleValue] : INFINITY;
    if (![port isKindOfClass:NSNumber.class] || [port doubleValue] != [port integerValue]
            || [port integerValue] < 1 || [port integerValue] > 30
            || !isfinite(age) || age < 0 || age > 5) return 0;
    return [port unsignedCharValue];
}

// Experimental, process-local adaptation of an actually open owned channel.
// It neither replaces SDP records nor changes the OS Bluetooth service.
@interface NativeServiceAdapter : NSObject <IOBluetoothHandsFreeDeviceDelegate>
@property(nonatomic, strong) IOBluetoothHandsFreeDevice *session;
@property(nonatomic, strong) IOBluetoothRFCOMMChannel *channel;
@property(nonatomic, strong) id receiver;
@property(nonatomic) BluetoothRFCOMMChannelID cachedPort;
@property(nonatomic) BluetoothRFCOMMChannelID verifiedPort;
@property(nonatomic) BOOL handed;
@property(nonatomic) BOOL connected;
@property(nonatomic) BOOL disconnected;
@property(nonatomic) BOOL callObserved;
@property(nonatomic) BOOL scoObserved;
@property(nonatomic) BOOL scoClosed;
@property(nonatomic) BOOL scoCompletionObserved;
@property(nonatomic, strong) NSNumber *scoCompletionStatus;
- (void)deliverActualOpen;
@end

@implementation NativeServiceAdapter
- (void)deliverActualOpen {
    if (self.channel.isOpen && [self.receiver respondsToSelector:@selector(rfcommChannelOpenComplete:status:)]) {
        emit(@{@"event": @"actual_open_adapted", @"channel_open": @YES}, 0);
        [self.receiver rfcommChannelOpenComplete:self.channel status:kIOReturnSuccess];
    }
}
- (void)handsFree:(IOBluetoothHandsFree *)device connected:(NSNumber *)value {
    if (device == self.session) {
        self.connected = value.intValue == 0;
        emit(@{@"event": @"native_service_connected", @"connected": @(self.connected)}, 0);
    }
}
- (void)handsFree:(IOBluetoothHandsFree *)device disconnected:(NSNumber *)value {
    if (device == self.session) self.disconnected = value.intValue == 0;
}
- (void)handsFree:(IOBluetoothHandsFreeDevice *)device isCallActive:(NSNumber *)value {
    if (device == self.session && value.intValue) self.callObserved = YES;
}
- (void)handsFree:(IOBluetoothHandsFreeDevice *)device callSetupMode:(NSNumber *)value {
    if (device == self.session && value.intValue) self.callObserved = YES;
}
- (void)handsFree:(IOBluetoothHandsFreeDevice *)device callHoldState:(NSNumber *)value {
    if (device == self.session && value.intValue) self.callObserved = YES;
}
- (void)handsFree:(IOBluetoothHandsFreeDevice *)device incomingCallFrom:(NSString *)number {
    (void)number;
    if (device == self.session) self.callObserved = YES;
}
- (void)handsFree:(IOBluetoothHandsFree *)device scoConnectionOpened:(NSNumber *)value {
    if (device == self.session) {
        self.scoCompletionObserved = YES; self.scoCompletionStatus = value;
        if (value.intValue == 0) self.scoObserved = YES;
        emit(@{@"event": @"audio_link_result", @"status": value}, 0);
    }
}
- (void)handsFree:(IOBluetoothHandsFree *)device scoConnectionClosed:(NSNumber *)value {
    if (device == self.session && value.intValue == 0) self.scoClosed = YES;
}
@end

static NSString *normalizedIdentifier(NSString *value) {
    return [[value componentsSeparatedByCharactersInSet:
        NSCharacterSet.alphanumericCharacterSet.invertedSet] componentsJoinedByString:@""].lowercaseString;
}

static NSUInteger channelCount(AudioDeviceID device, AudioObjectPropertyScope scope) {
    AudioObjectPropertyAddress address = {kAudioDevicePropertyStreamConfiguration, scope,
        kAudioObjectPropertyElementMain};
    UInt32 size = 0;
    if (AudioObjectGetPropertyDataSize(device, &address, 0, NULL, &size) != noErr
            || size < offsetof(AudioBufferList, mBuffers) || size > 65536) return 0;
    NSMutableData *data = [NSMutableData dataWithLength:size];
    if (AudioObjectGetPropertyData(device, &address, 0, NULL, &size, data.mutableBytes) != noErr
            || size > data.length || size < offsetof(AudioBufferList, mBuffers)) return 0;
    AudioBufferList *buffers = data.mutableBytes;
    if (buffers->mNumberBuffers > (size - offsetof(AudioBufferList, mBuffers)) / sizeof(AudioBuffer)) return 0;
    NSUInteger count = 0;
    for (UInt32 i = 0; i < buffers->mNumberBuffers; i++) count += buffers->mBuffers[i].mNumberChannels;
    return count;
}

static NSDictionary *ownedAudioMetadata(IOBluetoothDevice *device) {
    AudioObjectPropertyAddress address = {kAudioHardwarePropertyDevices, kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain};
    UInt32 size = 0;
    if (AudioObjectGetPropertyDataSize(kAudioObjectSystemObject, &address, 0, NULL, &size) != noErr
            || size > 65536 || size % sizeof(AudioDeviceID)) return @{@"audio_metadata_read": @NO};
    NSMutableData *data = [NSMutableData dataWithLength:size];
    if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &address, 0, NULL, &size, data.mutableBytes) != noErr)
        return @{@"audio_metadata_read": @NO};
    NSString *target = normalizedIdentifier(device.addressString);
    NSUInteger matched = 0, duplex = 0, bluetooth = 0;
    AudioDeviceID *identifiers = data.mutableBytes;
    for (NSUInteger i = 0; i < size / sizeof(AudioDeviceID); i++) {
        AudioObjectPropertyAddress transportAddress = {kAudioDevicePropertyTransportType,
            kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain};
        UInt32 transport = 0, transportSize = sizeof(transport);
        if (AudioObjectGetPropertyData(identifiers[i], &transportAddress, 0, NULL, &transportSize,
                &transport) != noErr || transport != kAudioDeviceTransportTypeBluetooth) continue;
        bluetooth++;
        AudioObjectPropertyAddress uidAddress = {kAudioDevicePropertyDeviceUID,
            kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain};
        CFStringRef uid = NULL; UInt32 uidSize = sizeof(uid);
        if (AudioObjectGetPropertyData(identifiers[i], &uidAddress, 0, NULL, &uidSize, &uid) != noErr || !uid) continue;
        NSString *value = CFBridgingRelease(uid);
        if (target.length != 12 || ![normalizedIdentifier(value) containsString:target]) continue;
        matched++;
        if (channelCount(identifiers[i], kAudioObjectPropertyScopeInput)
                && channelCount(identifiers[i], kAudioObjectPropertyScopeOutput)) duplex++;
    }
    // No device names, addresses, UIDs, recordings, playback or default changes.
    return @{@"audio_metadata_read": @YES, @"bluetooth_audio_device_count": @(bluetooth),
        @"owned_uid_matched_devices": @(matched), @"owned_duplex_devices": @(duplex), @"audio_io_started": @NO};
}

static char adapterKey;
static IOReturn openOwnedPreparedChannel(id device, SEL selector, IOBluetoothRFCOMMChannel **out,
        BluetoothRFCOMMChannelID identifier, id receiver) {
    (void)selector;
    NativeServiceAdapter *adapter = objc_getAssociatedObject(device, &adapterKey);
    emit(@{@"event": @"framework_requested_channel", @"channel": @(identifier)}, 0);
    if (!out || !adapter || adapter.handed || !adapter.channel.isOpen
            || (identifier != adapter.cachedPort && identifier != adapter.verifiedPort)) return kIOReturnNotReady;
    IOReturn result = [adapter.channel setDelegate:receiver];
    if (result != 0) return result;
    *out = adapter.channel;
    adapter.handed = YES; adapter.receiver = receiver;
    [adapter performSelector:@selector(deliverActualOpen) withObject:nil afterDelay:0];
    return kIOReturnSuccess;
}

static NSDictionary *checkNativeService(IOBluetoothDevice *device, IOBluetoothHandsFreeDevice *session,
        IOBluetoothRFCOMMChannel *channel, BluetoothRFCOMMChannelID cachedPort,
        BluetoothRFCOMMChannelID verifiedPort, BOOL audioMode, BOOL incomingAudio) {
    NativeServiceAdapter *adapter = [NativeServiceAdapter new];
    adapter.session = session; adapter.channel = channel;
    adapter.cachedPort = cachedPort; adapter.verifiedPort = verifiedPort;
    Class original = object_getClass(device);
    Class local = objc_allocateClassPair(original, "ESIMOwnedPreparedDevice", 0);
    SEL selector = @selector(openRFCOMMChannelAsync:withChannelID:delegate:);
    Method method = class_getInstanceMethod(original, selector);
    BOOL attempted = NO, connectedProperty = NO, disconnectedProperty = NO, exceptionSeen = NO;
    BOOL audioRequested = NO, scoProperty = NO;
    NSDictionary *audioMetadata = nil;
    if (!local || !method || !class_addMethod(local, selector, (IMP)openOwnedPreparedChannel,
            method_getTypeEncoding(method))) {
        if (local) objc_disposeClassPair(local);
        return @{@"status": @"native_adapter_unavailable", @"native_service_verified": @NO};
    }
    objc_registerClassPair(local);
    objc_setAssociatedObject(device, &adapterKey, adapter, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    object_setClass(device, local);
    session.delegate = adapter;
    @try {
        attempted = YES;
        [session connect];
        NSDate *end = [NSDate dateWithTimeIntervalSinceNow:10];
        while (!adapter.connected && !adapter.callObserved && !adapter.scoObserved && end.timeIntervalSinceNow > 0)
            [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:.05]];
        connectedProperty = session.isConnected;
        if (adapter.connected && connectedProperty) {
            emit(@{@"event": @"native_service_property", @"connected": @YES,
                @"sco_connected": @(session.isSCOConnected)}, 0);
            if (audioMode && !adapter.callObserved && !adapter.scoObserved && !session.isSCOConnected) {
                audioRequested = YES;
                audioLinkRequested = 1;
                emit(@{@"event": @"audio_link_requested", @"audio_io_started": @NO}, 0);
                if (incomingAudio) {
                    emit(@{@"event": @"incoming_audio_listener_ready", @"audio_io_started": @NO}, 0);
                } else [session connectSCO];
                end = [NSDate dateWithTimeIntervalSinceNow:6];
                while (!(incomingAudio ? adapter.scoObserved : adapter.scoCompletionObserved)
                        && !adapter.callObserved && end.timeIntervalSinceNow > 0)
                    [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:.05]];
                scoProperty = session.isSCOConnected;
                if (scoProperty && !adapter.callObserved) audioMetadata = ownedAudioMetadata(device);
                [session disconnectSCO];
                end = [NSDate dateWithTimeIntervalSinceNow:2];
                while (session.isSCOConnected && end.timeIntervalSinceNow > 0)
                    [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:.05]];
            } else if (!audioMode) {
                end = [NSDate dateWithTimeIntervalSinceNow:2];
                while (!adapter.callObserved && !adapter.scoObserved && end.timeIntervalSinceNow > 0)
                    [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:.05]];
            }
        }
    } @catch (NSException *exception) {
        (void)exception; exceptionSeen = YES;
    } @finally {
        if (attempted) {
            @try {
                if (audioRequested) [session disconnectSCO];
                [session disconnect];
                NSDate *end = [NSDate dateWithTimeIntervalSinceNow:5];
                while (!adapter.disconnected && end.timeIntervalSinceNow > 0)
                    [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:.05]];
                disconnectedProperty = !session.isConnected && !session.isSCOConnected;
            } @catch (NSException *exception) {
                (void)exception; exceptionSeen = YES;
            }
        }
        [NSObject cancelPreviousPerformRequestsWithTarget:adapter];
        session.delegate = nil;
        object_setClass(device, original);
        objc_setAssociatedObject(device, &adapterKey, nil, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        adapter.receiver = nil;
    }
    BOOL success = adapter.handed && adapter.connected && connectedProperty && adapter.disconnected
        && disconnectedProperty && !adapter.callObserved && !exceptionSeen && (audioMode || !adapter.scoObserved);
    BOOL audioSuccess = success && audioRequested && adapter.scoObserved && scoProperty;
    NSMutableDictionary *result = [@{@"status": @"native_service_observed", @"native_service_verified": @(success),
        @"transport_adapter_used": @(adapter.handed), @"service_connected_observed": @(adapter.connected),
        @"service_connected_property": @(connectedProperty), @"service_disconnected_observed": @(adapter.disconnected),
        @"service_disconnected_property": @(disconnectedProperty), @"call_observed": @(adapter.callObserved),
        @"sco_observed": @(adapter.scoObserved), @"sco_connected_property": @(scoProperty),
        @"sco_closed_callback": @(adapter.scoClosed), @"audio_requested": @(audioRequested),
        @"phone_audio_initiator_enabled": @(incomingAudio),
        @"audio_link_verified": @(audioSuccess), @"sco_completion_observed": @(adapter.scoCompletionObserved),
        @"sco_completion_status": adapter.scoCompletionStatus ?: NSNull.null,
        @"audio_io_started": @NO, @"exception_seen": @(exceptionSeen)} mutableCopy];
    if (audioMetadata) result[@"audio_devices"] = audioMetadata;
    return result;
}

@interface TransportProbe : NSObject <IOBluetoothRFCOMMChannelDelegate>
@property(nonatomic, strong) IOBluetoothDevice *device;
@property(nonatomic, strong) NSDictionary *config;
@property(nonatomic, strong) NSString *mode;
@property(nonatomic) BOOL queryCompleted;
@property(nonatomic) IOReturn queryResult;
@property(nonatomic) int exitCode;
@property(nonatomic, strong) NSMutableData *input;
@property(nonatomic, strong) NSArray<NSString *> *indicators;
@property(nonatomic) NSUInteger bytesReceived;
@property(nonatomic) NSInteger commandIndex;
@property(nonatomic) BOOL commandOK;
@property(nonatomic) BOOL expectedField;
@property(nonatomic) BOOL protocolFailed;
@property(nonatomic) BOOL callObserved;
@property(nonatomic) BOOL idleIndicators;
@property(nonatomic) NSInteger gatewayFeatures;
- (void)run;
- (int)check;
@end

@implementation TransportProbe
- (void)sdpQueryComplete:(IOBluetoothDevice *)device status:(IOReturn)status {
    if (device == self.device) {
        self.queryCompleted = YES;
        self.queryResult = status;
    }
}
- (void)rfcommChannelData:(IOBluetoothRFCOMMChannel *)channel data:(void *)data length:(size_t)length {
    (void)channel;
    if (![self.mode isEqualToString:@"--check-protocol"]) return;
    // Bounded status-only parsing; never print or persist received text.
    if (length > 4096 || self.bytesReceived + length > 8192
            || self.input.length + length > 4096) { self.protocolFailed = YES; return; }
    self.bytesReceived += length;
    [self.input appendBytes:data length:length];
    while (self.input.length && !self.protocolFailed && !self.callObserved) {
        const uint8_t *bytes = self.input.bytes;
        NSUInteger end = 0;
        while (end < self.input.length && bytes[end] != '\r' && bytes[end] != '\n') end++;
        if (end == self.input.length) break;
        NSString *line = [[NSString alloc] initWithBytes:bytes length:end encoding:NSASCIIStringEncoding];
        [self.input replaceBytesInRange:NSMakeRange(0, end + 1) withBytes:NULL length:0];
        if (!line) { self.protocolFailed = YES; break; }
        line = [line stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
        if (!line.length) continue;
        if ([line isEqualToString:@"RING"]) { self.callObserved = YES; continue; }
        if ([line isEqualToString:@"ERROR"] || [line hasPrefix:@"+CME ERROR:"]) {
            self.protocolFailed = YES; continue;
        }
        if ([line isEqualToString:@"OK"]) { self.commandOK = YES; continue; }
        if ([line hasPrefix:@"+CIEV:"]) {
            NSString *value = [line substringFromIndex:6];
            NSArray *parts = [value componentsSeparatedByString:@","];
            if (parts.count != 2) { self.protocolFailed = YES; continue; }
            NSScanner *indexScanner = [NSScanner scannerWithString:parts[0]];
            NSScanner *valueScanner = [NSScanner scannerWithString:parts[1]];
            NSInteger index, indicatorValue;
            if (![indexScanner scanInteger:&index] || !indexScanner.isAtEnd
                    || ![valueScanner scanInteger:&indicatorValue] || !valueScanner.isAtEnd
                    || indicatorValue < 0 || indicatorValue > 9) { self.protocolFailed = YES; continue; }
            index--;
            if (index < 0 || index >= (NSInteger)self.indicators.count) { self.protocolFailed = YES; continue; }
            NSString *name = self.indicators[index];
            if (([name isEqualToString:@"call"] || [name isEqualToString:@"callsetup"]
                    || [name isEqualToString:@"callheld"]) && indicatorValue != 0)
                self.callObserved = YES;
            continue;
        }
        if (self.commandIndex == 0 && [line hasPrefix:@"+BRSF:"]) {
            NSScanner *scanner = [NSScanner scannerWithString:[line substringFromIndex:6]];
            NSInteger features;
            if (![scanner scanInteger:&features] || !scanner.isAtEnd || features < 0 || features > 65535)
                self.protocolFailed = YES;
            else { self.gatewayFeatures = features; self.expectedField = YES; }
        } else if (self.commandIndex == 1 && [line hasPrefix:@"+CIND:"]) {
            NSRegularExpression *expression = [NSRegularExpression regularExpressionWithPattern:
                @"\"([a-zA-Z][a-zA-Z0-9_]{0,31})\"" options:0 error:nil];
            NSArray<NSTextCheckingResult *> *matches = [expression matchesInString:line options:0
                range:NSMakeRange(0, line.length)];
            NSMutableArray *names = [NSMutableArray new];
            for (NSTextCheckingResult *match in matches) [names addObject:[line substringWithRange:[match rangeAtIndex:1]]];
            if (names.count > 16 || [NSSet setWithArray:names].count != names.count
                    || ![names containsObject:@"call"] || ![names containsObject:@"callsetup"]
                    || ![names containsObject:@"callheld"]) self.protocolFailed = YES;
            else { self.indicators = names; self.expectedField = YES; }
        } else if (self.commandIndex == 2 && [line hasPrefix:@"+CIND:"]) {
            NSArray<NSString *> *values = [[line substringFromIndex:6] componentsSeparatedByString:@","];
            if (values.count != self.indicators.count) { self.protocolFailed = YES; continue; }
            for (NSUInteger i = 0; i < values.count; i++) {
                NSScanner *scanner = [NSScanner scannerWithString:values[i]]; NSInteger value;
                if (![scanner scanInteger:&value] || !scanner.isAtEnd || value < 0 || value > 9) {
                    self.protocolFailed = YES; break;
                }
                NSString *name = self.indicators[i];
                if (([name isEqualToString:@"call"] || [name isEqualToString:@"callsetup"]
                        || [name isEqualToString:@"callheld"]) && value != 0) self.callObserved = YES;
            }
            self.idleIndicators = !self.protocolFailed && !self.callObserved;
            self.expectedField = self.idleIndicators;
        }
    }
}
- (int)check {
    if (![self.device isPaired]) return emit(@{@"status": @"pairing_required"}, 3);
    if (!idle(self.config)) return emit(@{@"status": @"fresh_phone_idle_check_required"}, 3);
    if ([self.mode isEqualToString:@"--query"]) {
        IOReturn start = [self.device performSDPQuery:self];
        NSDate *end = [NSDate dateWithTimeIntervalSinceNow:12];
        while (start == 0 && !self.queryCompleted && end.timeIntervalSinceNow > 0)
            [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.1]];
        IOBluetoothSDPServiceRecord *record = self.device.handsFreeAudioGatewayServiceRecord;
        BluetoothRFCOMMChannelID channel = 0;
        IOReturn parse = record ? [record getRFCOMMChannelID:&channel] : -1;
        return emit(@{@"status": @"service_query_observed", @"query_start_status": @(start),
            @"query_completed": @(self.queryCompleted),
            @"query_result": self.queryCompleted ? @(self.queryResult) : NSNull.null,
            @"gateway_record_present": @(record != nil), @"gateway_channel": @(channel),
            @"channel_parse_status": @(parse), @"phone_commands": @0, @"audio_requested": @NO},
            start == 0 && self.queryCompleted && self.queryResult == 0 && record && parse == 0 ? 0 : 3);
    }
    IOBluetoothHandsFreeDevice *handsfree = [[IOBluetoothHandsFreeDevice alloc]
        initWithDevice:self.device delegate:nil];
    if (!handsfree || handsfree.isConnected || handsfree.isSCOConnected)
        return emit(@{@"status": @"existing_session_or_unavailable_framework", @"connections_started": @NO}, 3);
    if (!idle(self.config)) return emit(@{@"status": @"fresh_phone_idle_check_required"}, 3);
    if ([self.mode isEqualToString:@"--reset-link"]) {
        IOReturn closed = [self.device closeConnection];
        NSDate *settle = [NSDate dateWithTimeIntervalSinceNow:2];
        while (closed == 0 && self.device.isConnected && settle.timeIntervalSinceNow > 0)
            [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.1]];
        if (closed != 0 || self.device.isConnected)
            return emit(@{@"status": @"old_link_not_closed", @"close_status": @(closed)}, 3);
        if (!idle(self.config)) return emit(@{@"status": @"fresh_phone_idle_check_required"}, 3);
        IOReturn opened = [self.device openConnection];
        return emit(@{@"status": @"baseband_reset_observed", @"open_status": @(opened),
            @"baseband_connected": @(self.device.isConnected), @"phone_commands": @0,
            @"audio_requested": @NO}, opened == 0 && self.device.isConnected ? 0 : 3);
    }
    IOBluetoothSDPServiceRecord *record = self.device.handsFreeAudioGatewayServiceRecord;
    BluetoothRFCOMMChannelID identifier = 0;
    BOOL verifiedPort = [self.mode isEqualToString:@"--sync-verified-port"]
        || [self.mode isEqualToString:@"--check-protocol"]
        || [self.mode isEqualToString:@"--check-native-service"]
        || [self.mode isEqualToString:@"--check-audio-link"]
        || [self.mode isEqualToString:@"--check-incoming-audio-link"];
    if (verifiedPort) {
        identifier = verifiedGatewayPort(self.config);
        if (!identifier)
            return emit(@{@"status": @"fresh_verified_gateway_port_required", @"connections_started": @NO}, 3);
    } else if (!record || [record getRFCOMMChannelID:&identifier] != 0 || identifier == 0)
        return emit(@{@"status": @"gateway_channel_required"}, 3);
    self.input = [NSMutableData new]; self.commandIndex = -1;
    IOBluetoothRFCOMMChannel *channel = nil;
    IOReturn opened = [self.device openRFCOMMChannelSync:&channel withChannelID:identifier delegate:self];
    BOOL observed = channel.isOpen;
    NSDate *end = [NSDate dateWithTimeIntervalSinceNow:1.5];
    while (channel && !observed && end.timeIntervalSinceNow > 0) {
        [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.1]];
        observed = channel.isOpen;
    }
    NSUInteger completed = 0;
    BOOL incomingAudio = [self.mode isEqualToString:@"--check-incoming-audio-link"];
    BOOL audioMode = [self.mode isEqualToString:@"--check-audio-link"] || incomingAudio;
    BOOL nativeMode = [self.mode isEqualToString:@"--check-native-service"] || audioMode;
    NSDictionary *native = nil;
    if (nativeMode && opened == 0 && observed) {
        BluetoothRFCOMMChannelID cachedPort = 0;
        if (record) [record getRFCOMMChannelID:&cachedPort];
        native = checkNativeService(self.device, handsfree, channel, cachedPort, identifier, audioMode, incomingAudio);
    }
    BOOL protocolMode = [self.mode isEqualToString:@"--check-protocol"];
    if (protocolMode && opened == 0 && observed) {
        // Minimal SLC with no optional call, codec or audio negotiation features.
        NSArray<NSString *> *commands = @[@"AT+BRSF=0\r", @"AT+CIND=?\r", @"AT+CIND?\r", @"AT+CMER=3,0,0,1\r"];
        for (NSUInteger i = 0; i < commands.count && !self.protocolFailed && !self.callObserved; i++) {
            self.commandIndex = i; self.commandOK = NO; self.expectedField = i == 3;
            NSData *command = [commands[i] dataUsingEncoding:NSASCIIStringEncoding];
            if ([channel writeSync:(void *)command.bytes length:(UInt16)command.length] != 0) {
                self.protocolFailed = YES; break;
            }
            NSDate *replyEnd = [NSDate dateWithTimeIntervalSinceNow:3];
            while (!self.commandOK && !self.protocolFailed && !self.callObserved && channel.isOpen
                    && replyEnd.timeIntervalSinceNow > 0)
                [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:.05]];
            if (!self.commandOK || !self.expectedField || self.protocolFailed || self.callObserved) break;
            completed++;
        }
    }
    IOReturn closed = channel ? [channel closeChannel] : 0;
    NSDate *closeEnd = [NSDate dateWithTimeIntervalSinceNow:2];
    while (channel && channel.isOpen && closeEnd.timeIntervalSinceNow > 0)
        [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:.05]];
    BOOL closedProperty = !channel || !channel.isOpen;
    [channel setDelegate:nil];
    NSMutableDictionary *result = [@{@"status": @"synchronous_transport_observed", @"open_status": @(opened),
        @"channel_object_present": @(channel != nil), @"channel_open_observed": @(observed),
        @"close_status": @(closed), @"channel_closed_property": @(closedProperty),
        @"gateway_channel_used": @(identifier), @"verified_phone_port_used": @(verifiedPort),
        @"protocol_commands_completed": @(completed), @"protocol_handshake_verified": @((BOOL)(protocolMode && completed == 4)),
        @"call_observed": @(self.callObserved), @"phone_control_commands": @0, @"audio_requested": @NO,
        @"remote_call_verified": @NO} mutableCopy];
    if (native) [result addEntriesFromDictionary:native];
    return emit(result, opened == 0 && observed && closed == 0 && closedProperty
        && !self.callObserved && (!protocolMode || completed == 4)
        && (!nativeMode || [native[@"native_service_verified"] boolValue])
        && (!audioMode || [native[@"audio_link_verified"] boolValue]) ? 0 : 3);
}
- (void)run {
    signal(SIGALRM, deadline);
    alarm(30);
    @try { self.exitCode = [self check]; }
    @catch (NSException *exception) {
        (void)exception;
        self.exitCode = emit(@{@"status": @"framework_exception", @"cleanup_verified": @NO,
            @"audio_requested": @(audioLinkRequested != 0)}, 3);
    }
    alarm(0);
    [NSApp stop:nil];
    [NSApp postEvent:[NSEvent otherEventWithType:NSEventTypeApplicationDefined
        location:NSZeroPoint modifierFlags:0 timestamp:0 windowNumber:0 context:nil
        subtype:0 data1:0 data2:0] atStart:NO];
}
@end

static int parserTests(void) {
    NSArray *cases = @[
        @[@0, @"+BRSF: 39\r\nOK\r\n", @NO, @NO, @YES],
        @[@0, @"+BRSF: -1\r\n", @YES, @NO, @NO],
        @[@0, @"+BRSF: 39junk\r\n", @YES, @NO, @NO],
        @[@1, @"+CIND: (\"call\",(0,1)),(\"callsetup\",(0-3)),(\"callheld\",(0-2))\r\nOK\r\n", @NO, @NO, @YES],
        @[@1, @"+CIND: (\"call\",(0,1)),(\"call\",(0,1))\r\n", @YES, @NO, @NO],
        @[@2, @"+CIND: 0,0,0\r\nOK\r\n", @NO, @NO, @YES],
        @[@2, @"+CIND: 1,0,0\r\n", @NO, @YES, @NO],
        @[@2, @"+CIND: 0,garbage,0\r\n", @YES, @NO, @NO],
        @[@2, @"+CIND: 0,0\r\n", @YES, @NO, @NO],
        @[@3, @"+CIEV: 2,1\r\n", @NO, @YES, @NO],
        @[@3, @"+CIEV: 2,garbage\r\n", @YES, @NO, @NO],
        @[@3, @"+CIEV: 9,0\r\n", @YES, @NO, @NO],
        @[@3, @"RING\r\n", @NO, @YES, @NO],
        @[@3, @"ERROR\r\n", @YES, @NO, @NO],
        @[@0, @"+BRSF: 39", @NO, @NO, @NO]
    ];
    NSUInteger passed = 0;
    for (NSArray *test in cases) {
        TransportProbe *probe = [TransportProbe new]; probe.mode = @"--check-protocol";
        probe.input = [NSMutableData new]; probe.indicators = @[@"call", @"callsetup", @"callheld"];
        probe.commandIndex = [test[0] integerValue];
        NSData *data = [test[1] dataUsingEncoding:NSASCIIStringEncoding];
        // Feed byte by byte to verify split replies, delimiters and bounded accumulation.
        for (NSUInteger i = 0; i < data.length; i++)
            [probe rfcommChannelData:nil data:(void *)((const uint8_t *)data.bytes + i) length:1];
        if (probe.protocolFailed == [test[2] boolValue] && probe.callObserved == [test[3] boolValue]
                && (probe.commandOK && probe.expectedField) == [test[4] boolValue]) passed++;
    }
    TransportProbe *probe = [TransportProbe new]; probe.mode = @"--check-protocol";
    probe.input = [NSMutableData new]; uint8_t byte = 0;
    [probe rfcommChannelData:nil data:&byte length:4097];
    if (probe.protocolFailed) passed++;
    return emit(@{@"status": @"protocol_parser_tests", @"passed": @(passed), @"total": @(cases.count + 1),
        @"connections_started": @NO, @"phone_control_commands": @0, @"audio_requested": @NO},
        passed == cases.count + 1 ? 0 : 3);
}

int runTransportDiagnostic(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc == 2 && strcmp(argv[1], "--parser-tests") == 0) return parserTests();
        if (argc != 3 || (strcmp(argv[1], "--query") && strcmp(argv[1], "--sync")
                && strcmp(argv[1], "--reset-link") && strcmp(argv[1], "--sync-verified-port")
                && strcmp(argv[1], "--check-protocol") && strcmp(argv[1], "--check-native-service")
                && strcmp(argv[1], "--check-audio-link") && strcmp(argv[1], "--check-incoming-audio-link")))
            return emit(@{@"status": @"invalid_arguments"}, 2);
        struct stat stat;
        if (lstat(argv[2], &stat) || !S_ISREG(stat.st_mode) || stat.st_uid != getuid()
                || (stat.st_mode & 077) || stat.st_size < 1 || stat.st_size > 1024)
            return emit(@{@"status": @"private_target_file_required"}, 2);
        id config = [NSJSONSerialization JSONObjectWithData:[NSData dataWithContentsOfFile:@(argv[2])]
            options:0 error:nil];
        NSString *address = [config isKindOfClass:NSDictionary.class] ? config[@"target_address"] : nil;
        if (![address isKindOfClass:NSString.class] || [address rangeOfString:
                @"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$" options:NSRegularExpressionSearch].location == NSNotFound)
            return emit(@{@"status": @"invalid_target"}, 2);
        if (!idle(config)) return emit(@{@"status": @"fresh_phone_idle_check_required"}, 3);
        if ((strcmp(argv[1], "--sync-verified-port") == 0 || strcmp(argv[1], "--check-protocol") == 0
                || strcmp(argv[1], "--check-native-service") == 0)
                && !verifiedGatewayPort(config))
            return emit(@{@"status": @"fresh_verified_gateway_port_required", @"connections_started": @NO}, 3);
        if ((strcmp(argv[1], "--check-audio-link") == 0 || strcmp(argv[1], "--check-incoming-audio-link") == 0)
                && (!verifiedGatewayPort(config) || ![config[@"audio_link_check_authorized"] isEqual:@YES]))
            return emit(@{@"status": @"authorized_audio_link_check_required", @"connections_started": @NO}, 3);
        if (CBManager.authorization != CBManagerAuthorizationAllowedAlways)
            return emit(@{@"status": @"host_bluetooth_permission_required"}, 3);
        signal(SIGALRM, deadline);
        alarm(30);
        NSApplication *application = NSApplication.sharedApplication;
        [application setActivationPolicy:NSApplicationActivationPolicyAccessory];
        TransportProbe *probe = [TransportProbe new];
        probe.config = config; probe.mode = @(argv[1]); probe.exitCode = 2;
        probe.device = [IOBluetoothDevice deviceWithAddressString:address];
#ifdef TRANSPORT_DIAGNOSTIC_EMBEDDED
        @try { probe.exitCode = [probe check]; }
        @catch (NSException *exception) {
            (void)exception;
            probe.exitCode = emit(@{@"status": @"framework_exception", @"cleanup_verified": @NO,
                @"audio_requested": @(audioLinkRequested != 0)}, 3);
        }
#else
        [probe performSelector:@selector(run) withObject:nil afterDelay:0];
        [application run];
#endif
        alarm(0);
        return probe.exitCode;
    }
}

#ifndef TRANSPORT_DIAGNOSTIC_EMBEDDED
int main(int argc, const char *argv[]) {
    return runTransportDiagnostic(argc, argv);
}
#endif
