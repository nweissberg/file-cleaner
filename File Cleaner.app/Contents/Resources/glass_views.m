#import <AppKit/AppKit.h>
#import <QuartzCore/QuartzCore.h>

extern void queueBrowserEvent(NSDictionary *event);

@interface GlassBackdrop : NSView
@property(nonatomic) CGFloat radius;
@end

@implementation GlassBackdrop
- (CALayer *)makeBackingLayer {
    return [CAGradientLayer layer];
}

- (void)updateLayer {
    CAGradientLayer *gradient = (CAGradientLayer *)self.layer;
    NSAppearanceName appearance = [self.effectiveAppearance bestMatchFromAppearancesWithNames:
        @[NSAppearanceNameAqua, NSAppearanceNameDarkAqua]];
    BOOL dark = [appearance isEqualToString:NSAppearanceNameDarkAqua];
    NSColor *top = dark ? [NSColor colorWithSRGBRed:0.17 green:0.31 blue:0.42 alpha:1]
                        : [NSColor colorWithSRGBRed:0.69 green:0.83 blue:0.94 alpha:1];
    NSColor *middle = dark ? [NSColor colorWithSRGBRed:0.11 green:0.18 blue:0.28 alpha:1]
                           : [NSColor colorWithSRGBRed:0.85 green:0.91 blue:0.98 alpha:1];
    NSColor *bottom = dark ? [NSColor colorWithSRGBRed:0.20 green:0.15 blue:0.29 alpha:1]
                           : [NSColor colorWithSRGBRed:0.87 green:0.85 blue:0.96 alpha:1];
    gradient.colors = @[(id)bottom.CGColor, (id)middle.CGColor, (id)top.CGColor];
    gradient.locations = @[@0, @0.53, @1];
    gradient.startPoint = CGPointMake(0.9, 0);
    gradient.endPoint = CGPointMake(0.15, 1);
    gradient.cornerRadius = self.radius;
}

- (BOOL)wantsUpdateLayer { return YES; }

- (void)viewDidChangeEffectiveAppearance {
    [super viewDidChangeEffectiveAppearance];
    self.needsDisplay = YES;
}
@end

static NSView *glassSurface(NSView *body, CGFloat radius, BOOL clear) {
    if (@available(macOS 26.0, *)) {
        NSRect bounds = NSMakeRect(0, 0, body.frame.size.width, body.frame.size.height);
        NSView *surface = [[NSView alloc] initWithFrame:bounds];
        GlassBackdrop *backdrop = [[GlassBackdrop alloc] initWithFrame:bounds];
        backdrop.radius = radius;
        backdrop.wantsLayer = YES;
        [backdrop updateLayer];
        backdrop.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        [surface addSubview:backdrop];

        NSGlassEffectView *glass = [[NSGlassEffectView alloc] initWithFrame:bounds];
        glass.cornerRadius = radius;
        glass.style = clear ? NSGlassEffectViewStyleClear : NSGlassEffectViewStyleRegular;
        glass.tintColor = [NSColor colorWithName:@"File Cleaner Glass" dynamicProvider:^NSColor *(NSAppearance *appearance) {
            BOOL dark = [[appearance bestMatchFromAppearancesWithNames:@[NSAppearanceNameAqua, NSAppearanceNameDarkAqua]]
                         isEqualToString:NSAppearanceNameDarkAqua];
            return dark ? [NSColor colorWithSRGBRed:0.22 green:0.38 blue:0.56 alpha:0.24]
                        : [NSColor colorWithSRGBRed:0.66 green:0.80 blue:0.96 alpha:0.22];
        }];
        glass.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        glass.contentView = body;
        [surface addSubview:glass];
        return surface;
    }
    NSVisualEffectView *material = [[NSVisualEffectView alloc] initWithFrame:body.frame];
    material.material = NSVisualEffectMaterialSidebar;
    material.blendingMode = NSVisualEffectBlendingModeWithinWindow;
    material.wantsLayer = YES;
    material.layer.cornerRadius = radius;
    material.layer.masksToBounds = YES;
    body.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    [material addSubview:body];
    return material;
}

@interface SidebarTable : NSTableView
@end

@implementation SidebarTable
- (NSMenu *)menuForEvent:(NSEvent *)event {
    NSInteger index = [self rowAtPoint:[self convertPoint:event.locationInWindow fromView:nil]];
    if (index < 0) {
        return nil;
    }
    return [self viewAtColumn:0 row:index makeIfNecessary:YES].menu;
}
@end

@interface SidebarContent : NSView <NSTableViewDataSource, NSTableViewDelegate>
@property(nonatomic, strong) NSArray<NSDictionary *> *rows;
@property(nonatomic, strong) SidebarTable *table;
@property(nonatomic, strong) NSTextField *brand;
@property(nonatomic, strong) NSImageView *logo;
@property(nonatomic, strong) NSString *current;
@property(nonatomic) BOOL collapsed;
@end

@implementation SidebarContent
- (BOOL)isFlipped { return YES; }

- (instancetype)initWithFrame:(NSRect)frame {
    self = [super initWithFrame:frame];
    if (!self) {
        return nil;
    }
    self.logo = [[NSImageView alloc] initWithFrame:NSMakeRect(14, 14, 28, 28)];
    self.logo.image = NSApp.applicationIconImage;
    self.logo.imageScaling = NSImageScaleProportionallyDown;
    [self addSubview:self.logo];

    self.brand = [NSTextField labelWithString:@"File Cleaner"];
    self.brand.font = [NSFont systemFontOfSize:14 weight:NSFontWeightSemibold];
    self.brand.frame = NSMakeRect(50, 19, 130, 19);
    [self addSubview:self.brand];

    NSScrollView *scroll = [[NSScrollView alloc] initWithFrame:NSMakeRect(6, 50, frame.size.width - 12,
                                                                        MAX(0, frame.size.height - 58))];
    scroll.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    scroll.drawsBackground = NO;
    scroll.hasVerticalScroller = YES;
    scroll.autohidesScrollers = YES;
    scroll.scrollerStyle = NSScrollerStyleOverlay;
    self.table = [[SidebarTable alloc] initWithFrame:scroll.bounds];
    self.table.style = NSTableViewStyleSourceList;
    self.table.backgroundColor = NSColor.clearColor;
    self.table.headerView = nil;
    self.table.columnAutoresizingStyle = NSTableViewLastColumnOnlyAutoresizingStyle;
    self.table.intercellSpacing = NSMakeSize(0, 1);
    self.table.focusRingType = NSFocusRingTypeNone;
    self.table.delegate = self;
    self.table.dataSource = self;
    self.table.target = self;
    self.table.action = @selector(openRow:);
    [self.table addTableColumn:[[NSTableColumn alloc] initWithIdentifier:@"Sidebar"]];
    scroll.documentView = self.table;
    [self addSubview:scroll];
    return self;
}

- (void)applyConfiguration:(NSDictionary *)configuration {
    self.collapsed = [configuration[@"collapsed"] boolValue];
    self.brand.hidden = self.collapsed;
    self.rows = configuration[@"rows"];
    self.current = configuration[@"current"];
    [self.table reloadData];
    NSUInteger selected = [self.rows indexOfObjectPassingTest:^BOOL(NSDictionary *row, NSUInteger index, BOOL *stop) {
        (void)index; (void)stop;
        return [row[@"path"] isEqualToString:self.current];
    }];
    if (selected == NSNotFound) {
        [self.table deselectAll:nil];
    } else {
        [self.table selectRowIndexes:[NSIndexSet indexSetWithIndex:selected] byExtendingSelection:NO];
    }
}

- (NSInteger)numberOfRowsInTableView:(NSTableView *)table {
    (void)table;
    return self.rows.count;
}

- (CGFloat)tableView:(NSTableView *)table heightOfRow:(NSInteger)index {
    (void)table;
    NSString *kind = self.rows[index][@"kind"];
    return [kind isEqualToString:@"section"] ? 25 : 31;
}

- (BOOL)tableView:(NSTableView *)table isGroupRow:(NSInteger)index {
    (void)table;
    return [self.rows[index][@"kind"] isEqualToString:@"section"];
}

- (BOOL)tableView:(NSTableView *)table shouldSelectRow:(NSInteger)index {
    (void)table;
    return self.rows[index][@"command"] != nil;
}

- (NSView *)tableView:(NSTableView *)table viewForTableColumn:(NSTableColumn *)column row:(NSInteger)index {
    (void)column;
    NSDictionary *row = self.rows[index];
    BOOL group = [row[@"kind"] isEqualToString:@"section"];
    BOOL hint = [row[@"kind"] isEqualToString:@"hint"];
    CGFloat width = NSWidth(table.bounds);
    NSView *cell = [[NSView alloc] initWithFrame:NSMakeRect(0, 0, width, 31)];
    NSString *title = row[@"title"];
    NSString *symbol = row[@"symbol"];
    if (symbol) {
        CGFloat x = self.collapsed ? (width - 16) / 2 : 10;
        NSImageView *image = [[NSImageView alloc] initWithFrame:NSMakeRect(x, 7, 16, 17)];
        image.image = [NSImage imageWithSystemSymbolName:symbol accessibilityDescription:title];
        image.contentTintColor = NSColor.controlAccentColor;
        [cell addSubview:image];
    }
    if (!self.collapsed) {
        CGFloat x = symbol ? 35 : 10;
        NSTextField *label = [NSTextField labelWithString:title];
        label.lineBreakMode = NSLineBreakByTruncatingTail;
        label.frame = NSMakeRect(x, group ? 2 : 6, MAX(0, width - x - 7), 19);
        label.autoresizingMask = NSViewWidthSizable;
        label.font = [NSFont systemFontOfSize:group ? 11 : 13 weight:group ? NSFontWeightSemibold : NSFontWeightRegular];
        label.textColor = group || hint ? NSColor.secondaryLabelColor : NSColor.labelColor;
        [cell addSubview:label];
    }
    cell.toolTip = title;
    cell.accessibilityLabel = title;
    if ([row[@"kind"] isEqualToString:@"pin"]) {
        NSMenu *menu = [[NSMenu alloc] init];
        NSMenuItem *remove = [[NSMenuItem alloc] initWithTitle:@"Remove Pin" action:@selector(removePin:) keyEquivalent:@""];
        remove.target = self;
        remove.representedObject = row[@"path"];
        [menu addItem:remove];
        cell.menu = menu;
    }
    return cell;
}

- (void)openRow:(NSTableView *)sender {
    NSInteger index = sender.clickedRow >= 0 ? sender.clickedRow : sender.selectedRow;
    if (index >= 0 && (NSUInteger)index < self.rows.count) {
        NSDictionary *row = self.rows[index];
        if (row[@"command"]) {
            queueBrowserEvent(@{@"type": @"sidebar", @"command": row[@"command"], @"path": row[@"path"] ?: @""});
        }
    }
}

- (void)removePin:(NSMenuItem *)item {
    queueBrowserEvent(@{@"type": @"sidebar", @"command": @"removePin", @"path": item.representedObject});
}
@end

static SidebarContent *sidebarContent;
static NSView *sidebarGlassView;

void updateGlassSidebar(NSWindow *window, NSRect frame, NSString *configurationJSON) {
    if (!sidebarContent) {
        NSRect bounds = NSMakeRect(0, 0, frame.size.width, frame.size.height);
        sidebarContent = [[SidebarContent alloc] initWithFrame:bounds];
        sidebarGlassView = glassSurface(sidebarContent, 21, NO);
        sidebarGlassView.frame = frame;
        [window.contentView addSubview:sidebarGlassView];
    }
    if (!NSEqualRects(sidebarGlassView.frame, frame)) {
        sidebarGlassView.frame = frame;
    }
    if (configurationJSON) {
        NSData *data = [configurationJSON dataUsingEncoding:NSUTF8StringEncoding];
        NSDictionary *configuration = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        [sidebarContent applyConfiguration:configuration];
    }
}

void highlightGlassSidebar(BOOL highlighted) {
    sidebarGlassView.wantsLayer = YES;
    sidebarGlassView.layer.cornerRadius = 21;
    sidebarGlassView.layer.borderWidth = highlighted ? 2 : 0;
    sidebarGlassView.layer.borderColor = NSColor.controlAccentColor.CGColor;
}

void releaseGlassSidebar(void) {
    sidebarGlassView = nil;
    sidebarContent = nil;
}

@interface PinPanel : NSPanel
@end

@implementation PinPanel
- (BOOL)canBecomeKeyWindow { return YES; }
@end

@interface PinDots : NSView
@property(nonatomic, weak) NSSecureTextField *field;
@end

@implementation PinDots
- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    NSUInteger count = self.field.currentEditor ? self.field.currentEditor.string.length : self.field.stringValue.length;
    BOOL editing = self.field.currentEditor != nil;
    for (NSUInteger index = 0; index < 6; index++) {
        NSRect bounds = NSMakeRect(5 + 30 * index, 5, 18, 18);
        NSBezierPath *circle = [NSBezierPath bezierPathWithOvalInRect:bounds];
        if (index < count) {
            [NSColor.controlAccentColor setFill];
            [circle fill];
        } else {
            [(editing && index == count ? NSColor.controlAccentColor : NSColor.tertiaryLabelColor) setStroke];
            circle.lineWidth = editing && index == count ? 1.8 : 1.15;
            [circle stroke];
        }
    }
}

- (void)mouseDown:(NSEvent *)event {
    (void)event;
    [self.window makeFirstResponder:self.field];
    self.needsDisplay = YES;
}
@end

@interface PinPrompt : NSObject <NSTextFieldDelegate>
@property(nonatomic, strong) PinPanel *panel;
@property(nonatomic, strong) NSSecureTextField *pin;
@property(nonatomic, strong) NSSecureTextField *confirmation;
@property(nonatomic, strong) NSTextField *message;
@property(nonatomic, strong) NSMutableArray<PinDots *> *dots;
@property(nonatomic) BOOL waiting;
@end

@implementation PinPrompt
- (NSSecureTextField *)fieldInView:(NSView *)body y:(CGFloat)y title:(NSString *)title {
    NSSecureTextField *field = [[NSSecureTextField alloc] initWithFrame:NSMakeRect(72, y, 180, 28)];
    field.delegate = self;
    field.alphaValue = 0.01;
    field.bordered = NO;
    field.drawsBackground = NO;
    field.accessibilityLabel = title;
    [body addSubview:field];

    PinDots *dots = [[PinDots alloc] initWithFrame:field.frame];
    dots.field = field;
    [body addSubview:dots];
    [self.dots addObject:dots];
    return field;
}

- (void)showCreating:(BOOL)creating {
    CGFloat width = 318;
    CGFloat height = creating ? 278 : 217;
    NSRect bounds = NSMakeRect(0, 0, width, height);
    self.panel = [[PinPanel alloc] initWithContentRect:bounds styleMask:NSWindowStyleMaskBorderless
                                              backing:NSBackingStoreBuffered defer:NO];
    self.panel.releasedWhenClosed = NO;
    self.panel.opaque = NO;
    self.panel.backgroundColor = NSColor.clearColor;
    self.panel.hasShadow = YES;
    self.panel.movableByWindowBackground = YES;
    self.panel.title = @"File Cleaner";

    NSView *body = [[NSView alloc] initWithFrame:bounds];
    NSView *glass = glassSurface(body, 27, YES);
    if ([glass isKindOfClass:NSVisualEffectView.class]) {
        ((NSVisualEffectView *)glass).blendingMode = NSVisualEffectBlendingModeBehindWindow;
    }
    self.panel.contentView = glass;
    self.dots = [NSMutableArray array];

    NSImageView *icon = [[NSImageView alloc] initWithFrame:NSMakeRect((width - 34) / 2, height - 56, 34, 34)];
    icon.image = [NSImage imageWithSystemSymbolName:@"lock.shield" accessibilityDescription:nil];
    icon.contentTintColor = NSColor.controlAccentColor;
    [body addSubview:icon];

    NSTextField *heading = [NSTextField labelWithString:creating ? @"Set a PIN" : @"Unlock File Cleaner"];
    heading.font = [NSFont systemFontOfSize:19 weight:NSFontWeightSemibold];
    heading.alignment = NSTextAlignmentCenter;
    heading.frame = NSMakeRect(18, height - 87, width - 36, 24);
    [body addSubview:heading];

    self.pin = [self fieldInView:body y:height - 126 title:@"Six-digit PIN"];
    if (creating) {
        NSTextField *confirm = [NSTextField labelWithString:@"Confirm PIN"];
        confirm.alignment = NSTextAlignmentCenter;
        confirm.textColor = NSColor.secondaryLabelColor;
        confirm.frame = NSMakeRect(18, height - 154, width - 36, 17);
        [body addSubview:confirm];
        self.confirmation = [self fieldInView:body y:height - 185 title:@"Confirm PIN"];
        self.pin.nextKeyView = self.confirmation;
    }

    self.message = [NSTextField labelWithString:@""];
    self.message.font = [NSFont systemFontOfSize:11];
    self.message.textColor = NSColor.secondaryLabelColor;
    self.message.alignment = NSTextAlignmentCenter;
    self.message.lineBreakMode = NSLineBreakByTruncatingTail;
    self.message.frame = NSMakeRect(15, 62, width - 30, 18);
    [body addSubview:self.message];

    NSButton *cancel = [NSButton buttonWithTitle:@"Cancel" target:self action:@selector(cancel:)];
    NSButton *unlock = [NSButton buttonWithTitle:creating ? @"Set PIN" : @"Unlock"
                                        target:self action:@selector(submit:)];
    cancel.frame = NSMakeRect(51, 20, 100, 33);
    unlock.frame = NSMakeRect(166, 20, 100, 33);
    if (@available(macOS 26.0, *)) {
        cancel.bezelStyle = NSBezelStyleGlass;
        unlock.bezelStyle = NSBezelStyleGlass;
        unlock.bezelColor = NSColor.controlAccentColor;
    }
    cancel.keyEquivalent = @"\033";
    unlock.keyEquivalent = @"\r";
    [body addSubview:cancel];
    [body addSubview:unlock];

    [self.panel center];
    if (@available(macOS 14.0, *)) {
        [NSApp activate];
    } else {
        [NSApp activateIgnoringOtherApps:YES];
    }
    [self.panel makeKeyAndOrderFront:nil];
    [self.panel makeFirstResponder:self.pin];
}

- (void)redrawDots {
    for (PinDots *dots in self.dots) {
        dots.needsDisplay = YES;
    }
}

- (void)controlTextDidBeginEditing:(NSNotification *)notification {
    (void)notification;
    [self redrawDots];
}

- (void)controlTextDidEndEditing:(NSNotification *)notification {
    (void)notification;
    [self redrawDots];
}

- (void)controlTextDidChange:(NSNotification *)notification {
    NSTextField *field = notification.object;
    NSTextView *editor = (NSTextView *)field.currentEditor;
    NSString *value = editor.string;
    NSMutableString *digits = [NSMutableString string];
    for (NSUInteger index = 0; index < value.length && digits.length < 6; index++) {
        unichar character = [value characterAtIndex:index];
        if (character >= '0' && character <= '9') {
            [digits appendFormat:@"%C", character];
        }
    }
    if (![digits isEqualToString:value]) {
        editor.string = digits;
    }
    [self redrawDots];
}

- (BOOL)control:(NSControl *)control textView:(NSTextView *)editor doCommandBySelector:(SEL)selector {
    (void)control; (void)editor;
    if (selector == @selector(insertNewline:)) {
        [self submit:nil];
        return YES;
    }
    if (selector == @selector(cancelOperation:)) {
        [self cancel:nil];
        return YES;
    }
    return NO;
}

- (void)submit:(id)sender {
    (void)sender;
    if (!self.waiting) {
        self.waiting = YES;
        NSString *pin = self.pin.currentEditor ? self.pin.currentEditor.string : self.pin.stringValue;
        NSString *confirmed = self.confirmation.currentEditor ? self.confirmation.currentEditor.string : self.confirmation.stringValue;
        queueBrowserEvent(@{@"type": @"pin", @"value": pin ?: @"", @"confirmation": confirmed ?: @""});
    }
}

- (void)cancel:(id)sender {
    (void)sender;
    queueBrowserEvent(@{@"type": @"cancelPin"});
}

- (void)showFeedback:(NSString *)message clear:(BOOL)clear {
    self.message.stringValue = message;
    if (clear) {
        self.pin.currentEditor.string = @"";
        self.pin.stringValue = @"";
        [self.panel makeFirstResponder:self.pin];
        [self redrawDots];
    }
    self.waiting = NO;
}
@end

static PinPrompt *pinPrompt;

void beginNativePINPrompt(int creating) {
    dispatch_async(dispatch_get_main_queue(), ^{
        pinPrompt = [[PinPrompt alloc] init];
        [pinPrompt showCreating:creating != 0];
    });
}

void showNativePINFeedback(const char *message, int clear) {
    NSString *text = [NSString stringWithUTF8String:message];
    dispatch_async(dispatch_get_main_queue(), ^{
        [pinPrompt showFeedback:text clear:clear != 0];
    });
}

void endNativePINPrompt(void) {
    dispatch_async(dispatch_get_main_queue(), ^{
        [pinPrompt.panel orderOut:nil];
        pinPrompt = nil;
    });
}
