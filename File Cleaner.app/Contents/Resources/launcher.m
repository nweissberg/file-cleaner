// Find the installed python.org framework and run the UI inside this app's process.
#import <AppKit/AppKit.h>
#import <QuickLookThumbnailing/QuickLookThumbnailing.h>
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>
#include <dlfcn.h>
#include <stdlib.h>

static NSMutableArray<NSString *> *browserEvents;
static NSString *lastBrowserEvent;

void queueBrowserEvent(NSDictionary *event) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:event options:0 error:NULL];
    if (!data) {
        return;
    }
    if (!browserEvents) {
        browserEvents = [NSMutableArray array];
    }
    [browserEvents addObject:[[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding]];
}

const char *nextBrowserEvent(void) {
    lastBrowserEvent = browserEvents.firstObject;
    if (lastBrowserEvent) {
        [browserEvents removeObjectAtIndex:0];
    }
    return lastBrowserEvent.UTF8String;
}

void highlightGlassSidebar(BOOL highlighted);

@interface SidebarDrop : NSObject <NSWindowDelegate>
@property(nonatomic, strong) id<NSWindowDelegate> originalDelegate;
@property(nonatomic) CGFloat width;
@end

@implementation SidebarDrop
- (BOOL)respondsToSelector:(SEL)selector {
    return [super respondsToSelector:selector] || [self.originalDelegate respondsToSelector:selector];
}

- (id)forwardingTargetForSelector:(SEL)selector {
    return [self.originalDelegate respondsToSelector:selector] ? self.originalDelegate
                                                               : [super forwardingTargetForSelector:selector];
}

- (NSArray<NSURL *> *)foldersFromDrag:(id<NSDraggingInfo>)drag {
    NSWindow *window = drag.draggingDestinationWindow;
    NSView *view = window.contentView;
    NSPoint point = [view convertPoint:drag.draggingLocation fromView:nil];
    if (!NSPointInRect(point, view.bounds) || point.x - NSMinX(view.bounds) >= self.width) {
        return @[];
    }

    NSArray<NSURL *> *urls = [drag.draggingPasteboard readObjectsForClasses:@[NSURL.class]
        options:@{NSPasteboardURLReadingFileURLsOnlyKey: @YES}];
    NSMutableArray<NSURL *> *folders = [NSMutableArray array];
    for (NSURL *url in urls) {
        NSNumber *directory = nil;
        if ([url getResourceValue:&directory forKey:NSURLIsDirectoryKey error:NULL] && directory.boolValue) {
            [folders addObject:url];
        }
    }
    return folders;
}

- (NSDragOperation)draggingEntered:(id<NSDraggingInfo>)drag {
    return [self draggingUpdated:drag];
}

- (NSDragOperation)draggingUpdated:(id<NSDraggingInfo>)drag {
    BOOL accepted = (drag.draggingSourceOperationMask & NSDragOperationCopy) && [self foldersFromDrag:drag].count;
    highlightGlassSidebar(accepted);
    return accepted ? NSDragOperationCopy : NSDragOperationNone;
}

- (void)draggingExited:(id<NSDraggingInfo>)drag {
    (void)drag;
    highlightGlassSidebar(NO);
}

- (BOOL)prepareForDragOperation:(id<NSDraggingInfo>)drag {
    return [self draggingUpdated:drag] == NSDragOperationCopy;
}

- (BOOL)performDragOperation:(id<NSDraggingInfo>)drag {
    highlightGlassSidebar(NO);
    NSArray<NSURL *> *folders = [self foldersFromDrag:drag];
    if (!folders.count) {
        return NO;
    }
    queueBrowserEvent(@{@"type": @"drop", @"paths": [folders valueForKey:@"path"]});
    return YES;
}
@end

void releaseGlassSidebar(void);

static SidebarDrop *sidebarDrop;
static __weak NSWindow *sidebarWindow;

int configureSidebarDrop(const char *title, int width) {
    if (!title) {
        [sidebarWindow unregisterDraggedTypes];
        if (sidebarWindow.delegate == sidebarDrop) {
            sidebarWindow.delegate = sidebarDrop.originalDelegate;
        }
        sidebarDrop = nil;
        sidebarWindow = nil;
        releaseGlassSidebar();
        return 1;
    }
    if (!sidebarWindow) {
        NSString *windowTitle = [NSString stringWithUTF8String:title];
        for (NSWindow *window in NSApp.windows) {
            if (window.isVisible && [window.title isEqualToString:windowTitle]) {
                sidebarWindow = window;
                sidebarDrop = [[SidebarDrop alloc] init];
                sidebarDrop.originalDelegate = window.delegate;
                window.delegate = sidebarDrop;
                [window registerForDraggedTypes:@[NSPasteboardTypeFileURL]];
                break;
            }
        }
    }
    sidebarDrop.width = width;
    return sidebarWindow != nil;
}

@interface BrowserToolbar : NSObject <NSToolbarDelegate>
@property(nonatomic, strong) NSMutableDictionary<NSToolbarItemIdentifier, NSToolbarItem *> *items;
@end

@implementation BrowserToolbar
- (NSArray<NSToolbarItemIdentifier> *)toolbarDefaultItemIdentifiers:(NSToolbar *)toolbar {
    (void)toolbar;
    return @[@"sidebar", @"back", @"forward", @"up", NSToolbarFlexibleSpaceItemIdentifier, @"choose", @"scan"];
}

- (NSArray<NSToolbarItemIdentifier> *)toolbarAllowedItemIdentifiers:(NSToolbar *)toolbar {
    return [self toolbarDefaultItemIdentifiers:toolbar];
}

- (NSToolbarItem *)toolbar:(NSToolbar *)toolbar itemForItemIdentifier:(NSToolbarItemIdentifier)identifier
 willBeInsertedIntoToolbar:(BOOL)inserted {
    (void)toolbar;
    (void)inserted;
    NSDictionary<NSString *, NSArray<NSString *> *> *definitions = @{
        @"sidebar": @[@"Toggle Sidebar", @"sidebar.left"],
        @"back": @[@"Back", @"chevron.left"],
        @"forward": @[@"Forward", @"chevron.right"],
        @"up": @[@"Enclosing Folder", @"arrow.up"],
        @"choose": @[@"Choose Folder", @"folder"],
        @"scan": @[@"Refresh", @"arrow.clockwise"],
    };
    NSArray<NSString *> *definition = definitions[identifier];
    if (!definition) {
        return nil;
    }
    NSToolbarItem *item = [[NSToolbarItem alloc] initWithItemIdentifier:identifier];
    item.label = definition[0];
    item.paletteLabel = definition[0];
    item.toolTip = definition[0];
    item.image = [NSImage imageWithSystemSymbolName:definition[1] accessibilityDescription:definition[0]];
    item.target = self;
    item.action = @selector(performCommand:);
    item.autovalidates = NO;
    self.items[identifier] = item;
    return item;
}

- (void)performCommand:(NSToolbarItem *)item {
    queueBrowserEvent(@{@"type": @"toolbar", @"command": item.itemIdentifier});
}
@end

static BrowserToolbar *browserToolbar;

int configureBrowserToolbar(int enabled) {
    if (!sidebarWindow) {
        return 0;
    }
    if (!enabled) {
        browserToolbar = nil;
        return 1;
    }
    if (!browserToolbar) {
        browserToolbar = [[BrowserToolbar alloc] init];
        browserToolbar.items = [NSMutableDictionary dictionary];
        BrowserToolbar *controller = browserToolbar;
        dispatch_async(dispatch_get_main_queue(), ^{
            if (browserToolbar != controller || !sidebarWindow) {
                return;
            }
            NSToolbar *toolbar = [[NSToolbar alloc] initWithIdentifier:@"FileCleanerBrowser"];
            toolbar.delegate = controller;
            toolbar.displayMode = NSToolbarDisplayModeIconOnly;
            sidebarWindow.toolbarStyle = NSWindowToolbarStyleUnified;
            sidebarWindow.titleVisibility = NSWindowTitleHidden;
            sidebarWindow.toolbar = toolbar;
            toolbar.visible = YES;
        });
    }
    return 1;
}

void updateBrowserToolbar(int back, int forward, int up, int scanning) {
    BrowserToolbar *controller = browserToolbar;
    dispatch_async(dispatch_get_main_queue(), ^{
        if (controller != browserToolbar) {
            return;
        }
        controller.items[@"back"].enabled = back != 0;
        controller.items[@"forward"].enabled = forward != 0;
        controller.items[@"up"].enabled = up != 0;
        NSToolbarItem *scan = controller.items[@"scan"];
        NSString *label = scanning ? @"Stop Scan" : @"Refresh";
        if (![scan.label isEqualToString:label]) {
            scan.label = label;
            scan.toolTip = label;
            scan.image = [NSImage imageWithSystemSymbolName:(scanning ? @"stop.fill" : @"arrow.clockwise")
                                   accessibilityDescription:label];
        }
    });
}

void updateGlassSidebar(NSWindow *window, NSRect frame, NSString *configurationJSON);

int configureSidebarMaterial(int x, int y, int width, int height, const char *configuration) {
    if (!sidebarWindow || width <= 0 || height <= 0) {
        return 0;
    }
    NSString *json = configuration ? [NSString stringWithUTF8String:configuration] : nil;
    dispatch_async(dispatch_get_main_queue(), ^{
        NSView *content = sidebarWindow.contentView;
        if (!content) {
            return;
        }
        NSRect bounds = content.bounds;
        CGFloat originY = content.isFlipped ? NSMinY(bounds) + y : NSMaxY(bounds) - y - height;
        updateGlassSidebar(sidebarWindow, NSMakeRect(NSMinX(bounds) + x, originY, width, height), json);
    });
    return 1;
}

typedef void (*FolderAccessResult)(const char *path, const char *bookmark);

static NSMutableDictionary<NSString *, NSURL *> *activeFolderAccess;

static NSData *folderAccessBookmark(NSURL *folder) {
    return [folder bookmarkDataWithOptions:NSURLBookmarkCreationWithSecurityScope |
                                           NSURLBookmarkCreationSecurityScopeAllowOnlyReadAccess
              includingResourceValuesForKeys:nil relativeToURL:nil error:NULL];
}

static NSURL *restoreFolderBookmark(NSData *bookmark, BOOL *stale) {
    if (!bookmark) {
        return nil;
    }
    NSURL *url = [NSURL URLByResolvingBookmarkData:bookmark
                                         options:NSURLBookmarkResolutionWithSecurityScope |
                                                 NSURLBookmarkResolutionWithoutUI |
                                                 NSURLBookmarkResolutionWithoutMounting
                                   relativeToURL:nil bookmarkDataIsStale:stale error:NULL];
    if (!url.isFileURL || !url.path.length) {
        return nil;
    }
    if (!activeFolderAccess) {
        activeFolderAccess = [NSMutableDictionary dictionary];
    }
    NSString *path = url.path;
    NSURL *activeURL = activeFolderAccess[path];
    if (activeURL) {
        return activeURL;
    }
    if (![url startAccessingSecurityScopedResource]) {
        return nil;
    }
    activeFolderAccess[path] = url;
    return url;
}

void restoreFolderAccess(const char *encoded, FolderAccessResult receive) {
    @autoreleasepool {
        NSString *text = [NSString stringWithUTF8String:encoded];
        NSData *bookmark = text ? [[NSData alloc] initWithBase64EncodedString:text options:0] : nil;
        BOOL stale = NO;
        NSURL *url = restoreFolderBookmark(bookmark, &stale);
        if (url) {
            NSData *replacement = stale ? folderAccessBookmark(url) : nil;
            receive(url.fileSystemRepresentation,
                    [replacement base64EncodedStringWithOptions:0].UTF8String);
        }
    }
}

static BOOL folderAccessPending;

int chooseFolderAccess(const char *start) {
    if (folderAccessPending) {
        return 0;
    }
    folderAccessPending = YES;
    NSURL *initialFolder = [NSURL fileURLWithFileSystemRepresentation:start
                                                         isDirectory:YES relativeToURL:nil];
    dispatch_async(dispatch_get_main_queue(), ^{
        if (!folderAccessPending) {
            return;
        }
        NSOpenPanel *panel = [NSOpenPanel openPanel];
        panel.canChooseDirectories = YES;
        panel.canChooseFiles = NO;
        panel.treatsFilePackagesAsDirectories = YES;
        panel.prompt = @"Grant Access";
        panel.directoryURL = initialFolder;
        void (^complete)(NSModalResponse) = ^(NSModalResponse result) {
            if (!folderAccessPending) {
                return;
            }
            folderAccessPending = NO;
            NSURL *folder = result == NSModalResponseOK ? panel.URL : nil;
            if (!folder) {
                queueBrowserEvent(@{@"type": @"folder"});
                return;
            }
            NSData *bookmark = folderAccessBookmark(folder);
            BOOL stale = NO;
            NSURL *activeURL = restoreFolderBookmark(bookmark, &stale);
            NSMutableDictionary *event = [@{@"type": @"folder", @"path": folder.path} mutableCopy];
            if (activeURL) {
                event[@"bookmark"] = [bookmark base64EncodedStringWithOptions:0];
            }
            queueBrowserEvent(event);
        };
        if (sidebarWindow) {
            [panel beginSheetModalForWindow:sidebarWindow completionHandler:complete];
        } else {
            [panel beginWithCompletionHandler:complete];
        }
    });
    return 1;
}

void closeFolderAccess(void) {
    folderAccessPending = NO;
    for (NSURL *url in activeFolderAccess.allValues) {
        [url stopAccessingSecurityScopedResource];
    }
    activeFolderAccess = nil;
}

static QLThumbnailGenerationRequest *inspectorRequest;

void requestInspectorThumbnail(const char *path, int generation) {
    QLThumbnailGenerator *generator = QLThumbnailGenerator.sharedGenerator;
    if (inspectorRequest) {
        [generator cancelRequest:inspectorRequest];
        inspectorRequest = nil;
    }
    if (!path) {
        return;
    }
    NSURL *url = [NSURL fileURLWithFileSystemRepresentation:path isDirectory:NO relativeToURL:nil];
    QLThumbnailGenerationRequest *request = [[QLThumbnailGenerationRequest alloc]
        initWithFileAtURL:url size:CGSizeMake(192, 156) scale:1
        representationTypes:QLThumbnailGenerationRequestRepresentationTypeAll];
    inspectorRequest = request;
    [generator generateBestRepresentationForRequest:request completionHandler:
        ^(QLThumbnailRepresentation *representation, NSError *error) {
            (void)error;
            NSDictionary *values = [url resourceValuesForKeys:@[NSURLContentTypeKey, NSURLFileSizeKey,
                                                                 NSURLCreationDateKey] error:NULL];
            NSMutableDictionary *event = [@{@"type": @"thumbnail", @"generation": @(generation)} mutableCopy];
            UTType *type = values[NSURLContentTypeKey];
            if (type.localizedDescription) {
                event[@"kind"] = type.localizedDescription;
            }
            if (values[NSURLFileSizeKey]) {
                event[@"bytes"] = values[NSURLFileSizeKey];
            }
            NSDate *created = values[NSURLCreationDateKey];
            if (created) {
                event[@"created"] = @(created.timeIntervalSince1970);
            }
            if (representation.CGImage) {
                NSBitmapImageRep *bitmap = [[NSBitmapImageRep alloc] initWithCGImage:representation.CGImage];
                NSData *data = [bitmap representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
                if (data) {
                    event[@"png"] = [data base64EncodedStringWithOptions:0];
                }
            }
            dispatch_async(dispatch_get_main_queue(), ^{
                if (request == inspectorRequest) {
                    inspectorRequest = nil;
                    queueBrowserEvent(event);
                }
            });
        }];
}

static int showError(NSString *detail) {
    [NSApplication sharedApplication];
    [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
    [NSApp activateIgnoringOtherApps:YES];
    NSAlert *alert = [[NSAlert alloc] init];
    alert.messageText = @"File Cleaner couldn’t start";
    alert.informativeText = detail;
    [alert runModal];
    return EXIT_FAILURE;
}

int main(int argc __attribute__((unused)), char *argv[]) {
    @autoreleasepool {
        NSString *framework = @"/Library/Frameworks/Python.framework/Versions/Current";
        const char *library = [[framework stringByAppendingPathComponent:@"Python"] fileSystemRepresentation];
        void *python = dlopen(library, RTLD_NOW | RTLD_GLOBAL);
        if (!python) {
            return showError(@"File Cleaner uses the Python 3.10 or newer installer from python.org for macOS. Install Python for this Mac and open File Cleaner again.");
        }

        int (*runPython)(int, char **) = dlsym(python, "Py_BytesMain");
        const char *(*pythonVersion)(void) = dlsym(python, "Py_GetVersion");
        int major = 0, minor = 0;
        if (!runPython || !pythonVersion || sscanf(pythonVersion(), "%d.%d", &major, &minor) != 2 ||
            major != 3 || minor < 10) {
            return showError(@"File Cleaner needs Python 3.10 or newer from python.org.");
        }

        NSBundle *bundle = [NSBundle mainBundle];
        NSString *script = [bundle pathForResource:@"file_cleaner" ofType:@"py"];
        if (!script) {
            return showError(@"The Python files are missing from the app bundle.");
        }

        unsetenv("PYTHONPATH");
        unsetenv("PYTHONEXECUTABLE");
        unsetenv("__PYVENV_LAUNCHER__");
        setenv("PYTHONHOME", framework.fileSystemRepresentation, 1);
        // Keep the signed bundle free of bytecode caches.
        char *arguments[] = {argv[0], "-B", "-s", (char *)script.fileSystemRepresentation, NULL};
        return runPython(4, arguments);
    }
}
