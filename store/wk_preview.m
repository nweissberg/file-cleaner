#import <AppKit/AppKit.h>
#import <WebKit/WebKit.h>

typedef void (*PreviewLoadResult)(int);

@interface StorePreview : NSObject <WKNavigationDelegate>
@property(nonatomic, strong) WKWebView *view;
@property(nonatomic) PreviewLoadResult didLoad;
@end

@implementation StorePreview
- (void)webView:(WKWebView *)view decidePolicyForNavigationAction:(WKNavigationAction *)action
    decisionHandler:(void (^)(WKNavigationActionPolicy))decision {
    NSURL *url = action.request.URL;
    BOOL local = [url.scheme isEqualToString:@"http"] && [url.host isEqualToString:@"127.0.0.1"];
    BOOL blank = [url.absoluteString isEqualToString:@"about:blank"];
    decision(action.targetFrame && (local || blank) ? WKNavigationActionPolicyAllow
                                                    : WKNavigationActionPolicyCancel);
}

- (void)webView:(WKWebView *)view didFinishNavigation:(WKNavigation *)navigation {
    if (self.didLoad) self.didLoad(1);
}
- (void)webView:(WKWebView *)view didFailNavigation:(WKNavigation *)navigation withError:(NSError *)error {
    if (self.didLoad && error.code != NSURLErrorCancelled) self.didLoad(0);
}
- (void)webView:(WKWebView *)view didFailProvisionalNavigation:(WKNavigation *)navigation withError:(NSError *)error {
    [self webView:view didFailNavigation:navigation withError:error];
}
- (void)webViewWebContentProcessDidTerminate:(WKWebView *)view {
    if (self.didLoad) self.didLoad(0);
}
@end

void *createStorePreview(void *nativeParent, PreviewLoadResult didLoad) {
    NSView *parent = (__bridge NSView *)nativeParent;
    WKWebViewConfiguration *config = [[WKWebViewConfiguration alloc] init];
    config.websiteDataStore = WKWebsiteDataStore.nonPersistentDataStore;
    config.preferences.javaScriptCanOpenWindowsAutomatically = NO;
    if (@available(macOS 12.3, *)) {
        config.preferences.elementFullscreenEnabled = YES;
    }
    StorePreview *preview = [[StorePreview alloc] init];
    preview.didLoad = didLoad;
    preview.view = [[WKWebView alloc] initWithFrame:parent.bounds configuration:config];
    preview.view.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    preview.view.navigationDelegate = preview;
    [parent addSubview:preview.view];
    return (__bridge_retained void *)preview;
}

void closeStorePreview(void *handle) {
    StorePreview *preview = (__bridge_transfer StorePreview *)handle;
    preview.didLoad = NULL;
    preview.view.navigationDelegate = nil;
    [preview.view stopLoading];
    [preview.view removeFromSuperview];
}

void loadStorePreview(void *handle, const char *address) {
    StorePreview *preview = (__bridge StorePreview *)handle;
    NSURL *url = [NSURL URLWithString:[NSString stringWithUTF8String:address]];
    if (url) [preview.view loadRequest:[NSURLRequest requestWithURL:url]];
}

void scriptStorePreview(void *handle, const char *source) {
    StorePreview *preview = (__bridge StorePreview *)handle;
    [preview.view evaluateJavaScript:[NSString stringWithUTF8String:source] completionHandler:nil];
}

int trashStoreItem(const char *path) {
    @autoreleasepool {
        NSURL *url = [NSURL fileURLWithFileSystemRepresentation:path isDirectory:NO relativeToURL:nil];
        return [NSFileManager.defaultManager trashItemAtURL:url resultingItemURL:NULL error:NULL];
    }
}
