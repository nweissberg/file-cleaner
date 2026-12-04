// Host macOS Quick Look and the interactive geometry viewer in one preview window.
#import <AppKit/AppKit.h>
#import <QuickLookUI/QuickLookUI.h>
#import <SceneKit/SceneKit.h>
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>
#include <libproc.h>
#include <math.h>
#include <signal.h>
#include "preview_geometry.h"

static BOOL inRange(float value, float low, float high) {
    return isfinite(value) && value >= low && value <= high;
}

static SCNScene *sceneFromGeometry(NSData *data) {
    if (data.length < sizeof(FCGeometryHeader)) {
        return nil;
    }
    const uint8_t *bytes = data.bytes;
    FCGeometryHeader prefix;
    memcpy(&prefix, bytes, sizeof(prefix));
    if (prefix.magic != FC_GEOMETRY_MAGIC || prefix.meshCount == 0 || prefix.meshCount > FC_MAX_MESHES) {
        return nil;
    }

    SCNScene *scene = [SCNScene scene];
    NSUInteger offset = sizeof(prefix);
    NSUInteger vertices = 0, indices = 0;
    for (uint32_t i = 0; i < prefix.meshCount; ++i) {
        if (data.length - offset < sizeof(FCMeshHeader)) {
            return nil;
        }
        FCMeshHeader mesh;
        memcpy(&mesh, bytes + offset, sizeof(mesh));
        offset += sizeof(mesh);
        vertices += mesh.vertexCount;
        indices += mesh.indexCount;
        if (mesh.corners < 1 || mesh.corners > 3 || mesh.vertexCount == 0 || mesh.indexCount == 0 ||
            mesh.indexCount % mesh.corners || vertices > FC_MAX_VERTICES || indices > FC_MAX_INDICES ||
            !inRange(mesh.red, 0, 1) || !inRange(mesh.green, 0, 1) || !inRange(mesh.blue, 0, 1)) {
            return nil;
        }

        NSUInteger vertexBytes = mesh.vertexCount * sizeof(FCVertex);
        NSUInteger indexBytes = mesh.indexCount * sizeof(uint32_t);
        if (data.length - offset < vertexBytes + indexBytes) {
            return nil;
        }
        const FCVertex *points = (const FCVertex *)(bytes + offset);
        const uint32_t *order = (const uint32_t *)(bytes + offset + vertexBytes);
        for (uint32_t vertex = 0; vertex < mesh.vertexCount; ++vertex) {
            for (int axis = 0; axis < 3; ++axis) {
                if (!inRange(points[vertex].position[axis], -1.001f, 1.001f) ||
                    !inRange(points[vertex].normal[axis], -1, 1)) {
                    return nil;
                }
            }
        }
        for (uint32_t index = 0; index < mesh.indexCount; ++index) {
            if (order[index] >= mesh.vertexCount) {
                return nil;
            }
        }

        NSData *pointData = [data subdataWithRange:NSMakeRange(offset, vertexBytes)];
        offset += vertexBytes;
        NSData *indexData = [data subdataWithRange:NSMakeRange(offset, indexBytes)];
        offset += indexBytes;
        SCNGeometrySource *position = [SCNGeometrySource geometrySourceWithData:pointData
            semantic:SCNGeometrySourceSemanticVertex vectorCount:mesh.vertexCount floatComponents:YES
            componentsPerVector:3 bytesPerComponent:sizeof(float)
            dataOffset:offsetof(FCVertex, position) dataStride:sizeof(FCVertex)];
        SCNGeometrySource *normal = [SCNGeometrySource geometrySourceWithData:pointData
            semantic:SCNGeometrySourceSemanticNormal vectorCount:mesh.vertexCount floatComponents:YES
            componentsPerVector:3 bytesPerComponent:sizeof(float)
            dataOffset:offsetof(FCVertex, normal) dataStride:sizeof(FCVertex)];
        SCNGeometryPrimitiveType type = mesh.corners == 3 ? SCNGeometryPrimitiveTypeTriangles :
                                        mesh.corners == 2 ? SCNGeometryPrimitiveTypeLine :
                                                            SCNGeometryPrimitiveTypePoint;
        SCNGeometryElement *element = [SCNGeometryElement geometryElementWithData:indexData primitiveType:type
            primitiveCount:mesh.indexCount / mesh.corners bytesPerIndex:sizeof(uint32_t)];
        element.pointSize = 4;
        element.minimumPointScreenSpaceRadius = 2;
        element.maximumPointScreenSpaceRadius = 5;
        SCNGeometry *geometry = [SCNGeometry geometryWithSources:@[ position, normal ] elements:@[ element ]];
        SCNMaterial *material = [SCNMaterial material];
        material.diffuse.contents = [NSColor colorWithSRGBRed:mesh.red green:mesh.green blue:mesh.blue alpha:1];
        material.lightingModelName = mesh.corners == 3 ? SCNLightingModelPhong : SCNLightingModelConstant;
        material.doubleSided = YES;
        geometry.materials = @[ material ];
        [scene.rootNode addChildNode:[SCNNode nodeWithGeometry:geometry]];
    }
    return offset == data.length ? scene : nil;
}

@interface PreviewWindow : NSWindow
@end

@implementation PreviewWindow
- (void)keyDown:(NSEvent *)event {
    if (event.keyCode == 53) {
        [self performClose:nil];
    } else {
        [super keyDown:event];
    }
}
- (void)cancelOperation:(id)sender {
    [self performClose:sender];
}
@end

@interface Preview : NSObject <NSApplicationDelegate, NSWindowDelegate>
@property (strong) NSURL *url;
@property (strong) PreviewWindow *window;
@property (strong) NSTextField *details;
@property (strong) NSButton *metadataButton;
@property (strong) NSVisualEffectView *metadataPanel;
@property (strong) NSLayoutConstraint *metadataWidth;
@property (strong) NSDictionary *metadata;
@property (copy) NSString *kind;
@property (strong) NSView *content;
@property (strong) NSTask *worker;
@property (strong) dispatch_source_t terminationSignal;
@end

@implementation Preview
- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    self.window = [[PreviewWindow alloc] initWithContentRect:NSMakeRect(0, 0, 770, 610)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable
        backing:NSBackingStoreBuffered defer:NO];
    self.window.title = [NSString stringWithFormat:@"%@ — Preview", self.url.lastPathComponent];
    self.window.delegate = self;
    self.window.minSize = NSMakeSize(375, 300);
    [self.window center];

    NSView *container = self.window.contentView;
    self.details = [NSTextField labelWithString:@""];
    self.details.textColor = NSColor.secondaryLabelColor;
    self.details.lineBreakMode = NSLineBreakByTruncatingTail;
    self.details.translatesAutoresizingMaskIntoConstraints = NO;
    [container addSubview:self.details];
    self.metadataButton = [NSButton buttonWithTitle:@"Details" target:self action:@selector(toggleMetadata:)];
    if (@available(macOS 26.0, *)) {
        self.metadataButton.bezelStyle = NSBezelStyleGlass;
    }
    self.metadataButton.translatesAutoresizingMaskIntoConstraints = NO;
    self.metadataButton.toolTip = @"Show file metadata";
    [self.metadataButton setButtonType:NSButtonTypePushOnPushOff];
    [container addSubview:self.metadataButton];
    self.content = [[NSView alloc] init];
    self.content.translatesAutoresizingMaskIntoConstraints = NO;
    [container addSubview:self.content];
    self.metadataPanel = [[NSVisualEffectView alloc] init];
    self.metadataPanel.material = NSVisualEffectMaterialSidebar;
    self.metadataPanel.blendingMode = NSVisualEffectBlendingModeWithinWindow;
    self.metadataPanel.translatesAutoresizingMaskIntoConstraints = NO;
    self.metadataPanel.hidden = YES;
    [container addSubview:self.metadataPanel];
    self.metadataWidth = [self.metadataPanel.widthAnchor constraintEqualToConstant:0];
    [NSLayoutConstraint activateConstraints:@[
        [self.details.leadingAnchor constraintEqualToAnchor:container.leadingAnchor constant:13],
        [self.details.trailingAnchor constraintLessThanOrEqualToAnchor:self.metadataButton.leadingAnchor constant:-12],
        [self.details.centerYAnchor constraintEqualToAnchor:self.metadataButton.centerYAnchor],
        [self.metadataButton.topAnchor constraintEqualToAnchor:container.topAnchor constant:8],
        [self.metadataButton.trailingAnchor constraintEqualToAnchor:container.trailingAnchor constant:-12],
        [self.content.topAnchor constraintEqualToAnchor:self.metadataButton.bottomAnchor constant:8],
        [self.content.leadingAnchor constraintEqualToAnchor:container.leadingAnchor],
        [self.content.trailingAnchor constraintEqualToAnchor:self.metadataPanel.leadingAnchor],
        [self.content.bottomAnchor constraintEqualToAnchor:container.bottomAnchor],
        [self.metadataPanel.trailingAnchor constraintEqualToAnchor:container.trailingAnchor],
        [self.metadataPanel.topAnchor constraintEqualToAnchor:self.content.topAnchor],
        [self.metadataPanel.bottomAnchor constraintEqualToAnchor:container.bottomAnchor],
        self.metadataWidth,
    ]];

    NSArray *keys = @[ NSURLContentTypeKey, NSURLFileSizeKey, NSURLFileAllocatedSizeKey, NSURLCreationDateKey,
                        NSURLContentModificationDateKey, NSURLIsRegularFileKey, NSURLIsDirectoryKey ];
    NSDictionary *metadata = [self.url resourceValuesForKeys:keys error:nil];
    self.metadata = metadata;
    UTType *type = metadata[NSURLContentTypeKey];
    NSString *extension = self.url.pathExtension.lowercaseString;
    BOOL model = [@[ @"glb", @"obj", @"fbx" ] containsObject:extension];
    NSString *kind = model ? [NSString stringWithFormat:@"%@ model", extension.uppercaseString] :
                     type.localizedDescription ?: @"File";
    self.kind = kind;
    NSNumber *size = metadata[NSURLFileSizeKey];
    self.details.stringValue = size && ![metadata[NSURLIsDirectoryKey] boolValue] ?
        [NSString stringWithFormat:@"%@  ·  %@", kind,
            [NSByteCountFormatter stringFromByteCount:size.longLongValue countStyle:NSByteCountFormatterCountStyleFile]] :
        kind;
    if ([metadata[NSURLIsDirectoryKey] boolValue] || ([metadata[NSURLIsRegularFileKey] boolValue] && !model)) {
        QLPreviewView *quickLook = [[QLPreviewView alloc] initWithFrame:NSZeroRect style:QLPreviewViewStyleNormal];
        quickLook.autostarts = NO;
        quickLook.shouldCloseWithWindow = YES;
        [self showContent:quickLook];
        quickLook.previewItem = (id<QLPreviewItem>)self.url;
    } else if (model && [metadata[NSURLIsRegularFileKey] boolValue]) {
        [self showMessage:@"Loading model…" detail:nil];
        [self startModel:extension];
    } else {
        [self showMessage:@"Preview unavailable" detail:@"The selected file could not be read."];
    }
    [self.window makeKeyAndOrderFront:nil];
    [NSApp activateIgnoringOtherApps:YES];
}

- (void)toggleMetadata:(id)sender {
    (void)sender;
    BOOL show = self.metadataPanel.hidden;
    self.metadataPanel.hidden = !show;
    self.metadataWidth.constant = show ? 268 : 0;
    self.metadataButton.state = show ? NSControlStateValueOn : NSControlStateValueOff;
    self.window.minSize = NSMakeSize(show ? 590 : 375, 300);
    if (show && NSWidth(self.window.frame) < 590) {
        NSRect frame = self.window.frame;
        frame.size.width = 590;
        [self.window setFrame:frame display:YES];
    }
    if (!show || self.metadataPanel.subviews.count) {
        return;
    }

    NSDictionary *values = self.metadata;
    BOOL directory = [values[NSURLIsDirectoryKey] boolValue];
    NSNumber *size = directory ? nil : values[NSURLFileSizeKey];
    NSNumber *allocated = directory ? nil : values[NSURLFileAllocatedSizeKey];
    NSDate *created = values[NSURLCreationDateKey];
    NSDate *modified = values[NSURLContentModificationDateKey];
    NSArray<NSArray<NSString *> *> *fields = @[
        @[@"Kind", self.kind ?: @"—"],
        @[@"File size", size ? [NSByteCountFormatter stringFromByteCount:size.longLongValue
                                                            countStyle:NSByteCountFormatterCountStyleFile] : @"—"],
        @[@"Size on disk", allocated ? [NSByteCountFormatter stringFromByteCount:allocated.longLongValue
                                                                     countStyle:NSByteCountFormatterCountStyleFile] : @"—"],
        @[@"Created", created ? [NSDateFormatter localizedStringFromDate:created dateStyle:NSDateFormatterMediumStyle
                                                              timeStyle:NSDateFormatterShortStyle] : @"—"],
        @[@"Modified", modified ? [NSDateFormatter localizedStringFromDate:modified dateStyle:NSDateFormatterMediumStyle
                                                                  timeStyle:NSDateFormatterShortStyle] : @"—"],
    ];
    NSView *body = [[NSView alloc] initWithFrame:NSMakeRect(0, 0, 268, 232)];
    NSTextField *name = [NSTextField labelWithString:self.url.lastPathComponent];
    name.font = [NSFont systemFontOfSize:14 weight:NSFontWeightSemibold];
    name.lineBreakMode = NSLineBreakByTruncatingMiddle;
    name.toolTip = name.stringValue;
    name.frame = NSMakeRect(16, 202, 236, 18);
    [body addSubview:name];
    CGFloat y = 174;
    for (NSArray<NSString *> *field in fields) {
        NSTextField *label = [NSTextField labelWithString:field[0]];
        label.textColor = NSColor.secondaryLabelColor;
        label.font = [NSFont systemFontOfSize:10 weight:NSFontWeightSemibold];
        label.frame = NSMakeRect(16, y, 236, 13);
        [body addSubview:label];
        NSTextField *value = [NSTextField labelWithString:field[1]];
        value.selectable = YES;
        value.frame = NSMakeRect(16, y - 17, 236, 17);
        [body addSubview:value];
        y -= 37;
    }
    body.translatesAutoresizingMaskIntoConstraints = NO;
    [self.metadataPanel addSubview:body];
    [NSLayoutConstraint activateConstraints:@[
        [body.leadingAnchor constraintEqualToAnchor:self.metadataPanel.leadingAnchor],
        [body.topAnchor constraintEqualToAnchor:self.metadataPanel.topAnchor],
        [body.widthAnchor constraintEqualToConstant:268],
        [body.heightAnchor constraintEqualToConstant:232],
    ]];
}

- (void)showContent:(NSView *)view {
    for (NSView *previous in self.content.subviews) {
        [previous removeFromSuperview];
    }
    view.translatesAutoresizingMaskIntoConstraints = NO;
    [self.content addSubview:view];
    [NSLayoutConstraint activateConstraints:@[
        [view.leadingAnchor constraintEqualToAnchor:self.content.leadingAnchor],
        [view.trailingAnchor constraintEqualToAnchor:self.content.trailingAnchor],
        [view.topAnchor constraintEqualToAnchor:self.content.topAnchor],
        [view.bottomAnchor constraintEqualToAnchor:self.content.bottomAnchor],
    ]];
}

- (void)showMessage:(NSString *)title detail:(NSString *)detail {
    NSView *panel = [[NSView alloc] init];
    NSTextField *headline = [NSTextField labelWithString:title];
    headline.font = [NSFont systemFontOfSize:18 weight:NSFontWeightSemibold];
    NSMutableArray *labels = [NSMutableArray arrayWithObject:headline];
    if (detail) {
        NSTextField *description = [NSTextField wrappingLabelWithString:detail];
        description.alignment = NSTextAlignmentCenter;
        description.textColor = NSColor.secondaryLabelColor;
        [labels addObject:description];
    }
    NSStackView *stack = [NSStackView stackViewWithViews:labels];
    stack.orientation = NSUserInterfaceLayoutOrientationVertical;
    stack.alignment = NSLayoutAttributeCenterX;
    stack.spacing = 6;
    stack.translatesAutoresizingMaskIntoConstraints = NO;
    [panel addSubview:stack];
    [NSLayoutConstraint activateConstraints:@[
        [stack.centerXAnchor constraintEqualToAnchor:panel.centerXAnchor],
        [stack.centerYAnchor constraintEqualToAnchor:panel.centerYAnchor],
        [stack.leadingAnchor constraintGreaterThanOrEqualToAnchor:panel.leadingAnchor constant:20],
        [stack.trailingAnchor constraintLessThanOrEqualToAnchor:panel.trailingAnchor constant:-20],
    ]];
    [self showContent:panel];
}

- (void)startModel:(NSString *)extension {
    NSTask *worker = [[NSTask alloc] init];
    NSURL *executable = NSBundle.mainBundle.executableURL;
    worker.executableURL = [[executable URLByDeletingLastPathComponent] URLByAppendingPathComponent:@"Model Import"];
    worker.arguments = @[ self.url.path, extension ];
    NSPipe *output = [NSPipe pipe];
    worker.standardOutput = output;
    worker.standardError = NSFileHandle.fileHandleWithNullDevice;
    worker.standardInput = NSFileHandle.fileHandleWithNullDevice;
    if (![worker launchAndReturnError:nil]) {
        [self showMessage:@"3D preview unavailable" detail:@"The bundled model importer couldn’t start."];
        return;
    }
    self.worker = worker;
    dispatch_source_t memoryWatch = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0,
                                                            dispatch_get_main_queue());
    __block BOOL memoryLimit = NO;
    dispatch_source_set_timer(memoryWatch, dispatch_time(DISPATCH_TIME_NOW, 50 * NSEC_PER_MSEC),
                              50 * NSEC_PER_MSEC, 20 * NSEC_PER_MSEC);
    dispatch_source_set_event_handler(memoryWatch, ^{
        struct rusage_info_v2 usage;
        if (worker.running && proc_pid_rusage(worker.processIdentifier, RUSAGE_INFO_V2,
                                              (rusage_info_t *)&usage) == 0 &&
            usage.ri_phys_footprint > 768ULL * 1024 * 1024) {
            memoryLimit = YES;
            kill(worker.processIdentifier, SIGKILL);
        }
    });
    dispatch_resume(memoryWatch);
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        const NSUInteger limit = sizeof(FCGeometryHeader) + FC_MAX_MESHES * sizeof(FCMeshHeader) +
                                 FC_MAX_VERTICES * sizeof(FCVertex) + FC_MAX_INDICES * sizeof(uint32_t);
        NSMutableData *data = [NSMutableData data];
        NSFileHandle *reader = output.fileHandleForReading;
        for (;;) {
            @autoreleasepool {
                NSData *chunk = [reader readDataUpToLength:65536 error:nil];
                if (!chunk.length) {
                    break;
                }
                if (chunk.length > limit - data.length) {
                    [reader closeFile];
                    if (worker.running) {
                        [worker terminate];
                    }
                    break;
                }
                [data appendData:chunk];
            }
        }
        [worker waitUntilExit];
        dispatch_async(dispatch_get_main_queue(), ^{
            dispatch_source_cancel(memoryWatch);
            self.worker = nil;
            [self displayModel:data status:memoryLimit ? FC_MODEL_TOO_LARGE : worker.terminationStatus];
        });
    });
}

- (void)displayModel:(NSData *)data status:(int)status {
    SCNScene *scene = status == 0 ? sceneFromGeometry(data) : nil;
    if (!scene) {
        NSString *detail;
        switch (status) {
            case FC_MODEL_UNREADABLE: detail = @"The model is empty or couldn’t be read."; break;
            case FC_MODEL_TOO_LARGE: detail = @"The model exceeds the size or geometry limit for a quick preview."; break;
            case FC_MODEL_ISOLATION_FAILED: detail = @"The isolated model importer couldn’t start."; break;
            case SIGALRM:
            case SIGXCPU: detail = @"Loading this model exceeded the preview time limit."; break;
            default: detail = @"File Cleaner couldn’t read geometry from this model."; break;
        }
        [self showMessage:@"3D preview unavailable" detail:detail];
        return;
    }
    SCNView *view = [[SCNView alloc] initWithFrame:NSZeroRect options:nil];
    view.scene = scene;
    view.backgroundColor = [NSColor colorWithSRGBRed:0.12 green:0.15 blue:0.20 alpha:1];
    view.autoenablesDefaultLighting = YES;
    view.antialiasingMode = SCNAntialiasingModeMultisampling4X;
    SCNNode *camera = [SCNNode node];
    camera.camera = [SCNCamera camera];
    camera.camera.fieldOfView = 45;
    camera.position = SCNVector3Make(2.1, 1.4, 3.4);
    [camera lookAt:SCNVector3Zero];
    [scene.rootNode addChildNode:camera];
    view.pointOfView = camera;
    view.allowsCameraControl = YES;
    view.defaultCameraController.target = SCNVector3Zero;
    self.details.stringValue = [self.details.stringValue stringByAppendingString:@"  ·  Drag to rotate  ·  Scroll to zoom"];
    [self showContent:view];
}

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender {
    return YES;
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    if (self.worker.running) {
        [self.worker terminate];
    }
}
@end

int main(int argc, const char *argv[]) {
    if (argc != 2) {
        return EXIT_FAILURE;
    }
    @autoreleasepool {
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyAccessory];
        Preview *delegate = [[Preview alloc] init];
        NSString *path = [NSFileManager.defaultManager stringWithFileSystemRepresentation:argv[1] length:strlen(argv[1])];
        delegate.url = [NSURL fileURLWithPath:path].URLByResolvingSymlinksInPath;
        app.delegate = delegate;

        NSMenu *menu = [[NSMenu alloc] init];
        NSMenuItem *item = [[NSMenuItem alloc] init];
        NSMenu *commands = [[NSMenu alloc] initWithTitle:@"Preview"];
        [commands addItemWithTitle:@"Close Preview" action:@selector(performClose:) keyEquivalent:@"w"];
        NSMenuItem *details = [commands addItemWithTitle:@"File Details" action:@selector(toggleMetadata:) keyEquivalent:@"i"];
        details.target = delegate;
        item.submenu = commands;
        [menu addItem:item];
        app.mainMenu = menu;

        // Close the renderer when the Python browser replaces this preview or exits.
        signal(SIGTERM, SIG_IGN);
        delegate.terminationSignal = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0,
                                                             dispatch_get_main_queue());
        dispatch_source_set_event_handler(delegate.terminationSignal, ^{ [NSApp terminate:nil]; });
        dispatch_resume(delegate.terminationSignal);
        [app run];
    }
    return EXIT_SUCCESS;
}
