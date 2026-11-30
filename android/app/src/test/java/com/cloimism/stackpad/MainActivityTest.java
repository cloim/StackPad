package com.cloimism.stackpad;

import static org.junit.Assert.*;

import org.junit.Test;

public class MainActivityTest {

    @Test
    public void buildSelectPadScript_acceptsValidPadIds() {
        String script = MainActivity.buildSelectPadScript("abc123_def-456");
        assertNotNull(script);
        assertTrue(script.contains("\"abc123_def-456\""));
    }

    @Test
    public void buildSelectPadScript_rejectsInjectionAndInvalidIds() {
        assertNull(MainActivity.buildSelectPadScript(null));
        assertNull(MainActivity.buildSelectPadScript(""));
        assertNull(MainActivity.buildSelectPadScript("x'}));document.title='INJECTED';//"));
        assertNull(MainActivity.buildSelectPadScript("../other"));
        assertNull(MainActivity.buildSelectPadScript("a".repeat(65)));
    }
}
