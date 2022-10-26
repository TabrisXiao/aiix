
#ifndef test_program_hpp
#define test_program_hpp
#include "dgraph/include/dgraph.hpp"
#include "logging/logging.hpp"

using namespace mpl;
bool test_module()
{
    dummyModule m1, m2;
    dvalue<int> v1(137), v3(2718);
    float pi6 = 3.14159;
    dvalue<float> v2(pi6);
    auto vptr1 = m1.handle(v1);
    auto vptr2 = m1.handle(v2);
    if (vptr1->data() != 137 || vptr2->data() != pi6)
    {
        runtimelog_error() << "module::handle: the handled ptr returns incorrect data!\n";
        runtimelog_error() << " input/return : " << 137 << " : " << vptr1->data() << std::endl;
        runtimelog_error() << " input/return : " << pi6 << " : " << vptr2->data() << std::endl;
        return 1;
    }
    if (m1.isReady())
        runtimelog_error() << "module::isReady: module bReady status while v1.bReady="<<vptr1->isReady()<<"\n";
    v1.setReady();
    if (m1.isReady())
        runtimelog_error() << "module::isReady: module bReady status while v2.bReady="<<vptr2->isReady()<<"\n";
    v2.setReady();
    if (!m1.isReady())
        runtimelog_error() << "module::isReady: failed to check bReady status\n";
    m1.addValue(&v3);
    if (m1.getOutEdges().size() ==0)
        runtimelog_error() << "module::isReady: wrong bReady status after added a new value!\n";
    runtimelog_trace() << "passed the test---\n";
    return 0;
}

class debugmodule : public module
{
public:
    debugmodule(int v) : data(v) {}
    virtual ~debugmodule() { /*runtimelog_trace() << "delete: " << __func__ << std::endl;*/ }
    int data = 0;
    virtual void run() override final
    {
        if (data != 137)
            runtimelog_error() << "flow::run: type cast cause memory issues!\n";
    }
};

bool test_flow()
{
    flow p;
    auto ptr = p.create<debugmodule>(137);
    if (ptr->data != 137 || dynamic_cast<debugmodule *>(p.getModules()[0])->data != 137)
        runtimelog_error() << "flow::create: created value mismatchs the returned value!\n";
    auto ptr1 = p.create<debugmodule>(138);
    p.setEntry(ptr);
    p.run();
    runtimelog_trace() << "passed the test---\n";
    return 0;
}

#endif