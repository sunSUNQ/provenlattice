// E3 fixture (issue-pilot#156): out-of-line C++ member definitions.
// Every CALLS reference below must carry source_qualified_name == the
// defining node's qualified_name (no File fallback), except the file-level
// global_init call which is a genuine file-scope call point and must keep
// the File fallback WITH the owner_fallback diagnostic marker.
int helper_global() { return 0; }

// file-level class, in-class + out-of-line members
class Foo {
public:
    void bar();
    void baz() { helper_global(); }   // in-class: owner must stay "Foo.baz"
};

void Foo::bar() {
    helper_global();                   // owner must be "Foo.bar"
}

namespace ns {
class Service {
public:
    int run(int);
    int run(double);
};
}

int ns::Service::run(int) {            // qualified out-of-line form
    helper_global();                   // owner must be "ns.Service.run"
    return 1;
}
int ns::Service::run(double) {         // overload: same owner, folding unchanged
    helper_global();                   // owner must be "ns.Service.run"
    return 2;
}

// nested class, out-of-line
class Outer {
public:
    class Inner {
    public:
        void m();
    };
};

void Outer::Inner::m() {
    helper_global();                   // owner must be "Outer.Inner.m"
}

// namespace-wrapped out-of-line definition
namespace demo2 {
class Widget {
public:
    void work();
};
void Widget::work() {
    helper_global();                   // owner must be "demo2.Widget.work"
}
}

// class template, out-of-line member
template <class T>
class Box {
public:
    void put();
};

template <class T>
void Box<T>::put() {
    helper_global();                   // owner must be "Box<T>.put"
}

// same member name in different classes
class A {
public:
    void f();
};
class B {
public:
    void f();
};
void A::f() {
    helper_global();                   // owner must be "A.f"
}
void B::f() {
    helper_global();                   // owner must be "B.f"
}

// free function control: unchanged behavior
void free_fn() {
    helper_global();                   // owner must be "free_fn"
}

// file-level call point: genuine File fallback, must carry owner_fallback
int global_init = helper_global();
