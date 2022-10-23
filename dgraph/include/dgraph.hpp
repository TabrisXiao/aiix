
#ifndef DGRAPH_H
#define DGRAPH_H
#include <vector>
#include <iostream>
#include <queue>

namespace dgl
{

    class vertex;
    class edge
    {
    public:
        edge() = default;
        virtual ~edge() {}
        void attachTo(vertex &v) { vertexTo = &v; }
        void attachFrom(vertex &v) { vertexFrom = &v; }
        void connect(vertex &vfrom, vertex &vto);

        vertex *getReceiver() { return vertexTo; }
        vertex *getSender() { return vertexFrom; }

        vertex *vertexFrom = nullptr, *vertexTo = nullptr;
    };
    class vertex
    {
    public:
        vertex() = default;
        virtual ~vertex() {}
        vertex(vertex &rhs)
        {
            bExplored = rhs.bExplored;

            inEdges.reserve(rhs.inEdges.size());
            copy(inEdges.begin(), inEdges.end(), inEdges.begin());
            outEdges.reserve(rhs.outEdges.size());
            copy(outEdges.begin(), outEdges.end(), outEdges.begin());
        }
        vertex(vertex &&rhs) : inEdges(std::move(rhs.getInEdges())),
                               outEdges(std::move(rhs.getOutEdges())),
                               bExplored(rhs.bExplored)
                               //_value(rhs._value)
        {
            rhs.~vertex();
        }
        //
        // attach this vertex to/from some edges
        //
        template <typename... ARGS>
        void attachTo(ARGS &...args)
        {
            auto edges = {&args...};
            for (auto e : edges)
            {
                outEdges.push_back(e);
                e->attachFrom(*this);
            }
        }

        template <typename... ARGS>
        void attachFrom(ARGS &...args)
        {
            auto edges = {&args...};
            for (auto e : edges)
            {
                inEdges.push_back(e);
                e->attachTo(*this);
            }
        }

        template <typename callable>
        vertex *walk(vertex *entry_v, callable &fn)
        {
            // the callable function should return a bool to indicate
            // if the walk should be stopped or not (true for stop)
            std::vector<vertex *> vertice_buffer;

            vertex *return_ptr = nullptr;
            std::queue<vertex *> _vq;
            _vq.push(entry_v);

            while (_vq.size())
            {
                auto v = _vq.front();
                _vq.pop();
                auto bkey = fn(v);
                v->bExplored = 1;
                if (bkey)
                {
                    return_ptr = v;
                    break;
                }
                vertice_buffer.push_back(v);
                auto edges = v->getOutEdges();
                for (auto &e : edges)
                {
                    if (auto vn = e->getReceiver())
                    {
                        if (!(vn->bExplored))
                        {
                            _vq.push(vn);
                        }
                    }
                }
            }
            for (auto &v : vertice_buffer)
            {
                v->reset();
            }
            return return_ptr;
        }
        bool isExplored(){ return bExplored; }
        void setExplored(bool key){ bExplored = key;}
        void detach();

        std::vector<edge *> &getInEdges() { return inEdges; }
        std::vector<edge *> &getOutEdges() { return outEdges; }

        void reset() { bExplored = 0; }

        std::vector<edge *> inEdges;
        std::vector<edge *> outEdges;

        // check if all the outgoing vertice have been marked as explored
        bool isExploredOugoingVertex();
        // check if all the incoming vertice have been marked as explored
        bool isExploredIncomingVertex();

        // status variable used by walk algorithm
        bool bExplored = 0;

        //int _value = 0;
        //void print() { std::cout << "vertex value: " << _value << std::endl; }
    };

    

    class tree
    {
    public:
        tree() = default;

        template <typename callable>
        void BFWalk(callable &fn);

        template <typename callable>
        void DFWalk(callable &fn);

        vertex *entry_vertex;
    };
}

// module programing library
namespace mpl
{
    using namespace dgl;
    class value;
    class module : public vertex
    {
    public:
        module() = default;
        virtual ~module() {}
        // the major task and logic of the module should wrapped into
        // this `run` function, and it will be called exactly once when
        // running the program. The module will be run only if the key
        // `bReady` = 1.
        virtual void run() = 0;

        // Accept the value v as input for this module.
        // It will register the v as a edge attached to this module,
        // and return the pointer to itself. Module should create a pointer
        // to hold the input.
        template <typename T>
        T *handle(T &v)
        {
            attachFrom(dynamic_cast<value &>(v));
            return &v;
        }

        void addValue(value *v)
        {
            attachTo(*v);
        }

        // this function checks if all input values are ready. it return 1 if
        // this module is ready to call the function `run()`. The criteria is
        // if all the inputs were ready.
        bool isReady();

        // Check if the module had been ran before.

        bool bReady = 0;
        std::string _name = "";
    };

    class value : public edge
    {
    public:
        value() = default;
        virtual ~value() {}
        bool isReady() { return bReady; }
        void setReady() { bReady = 1; }
        bool bReady = 0;
    };

    template <typename T>
    class dvalue : public value
    {
    public:
        dvalue() = default;
        virtual ~dvalue() {}
        dvalue(T v) : val(v) {}
        T data() { return val; }

        T val;
    };

    class dummyModule : public module
    {
    public:
        dummyModule() = default;
        void run() override final {}
    };

    template <typename T>
    class wrapValue : public value
    {
    public:
        wrapValue(T *p) : _ptr(p) {}
        T *ptr() { return _ptr; }
        T *_ptr;
    };

    // flow is a type of program consists by modules linked together,
    // each module is supposed to be ran one or more times.
    class flow : public module
    {
    public:
        flow() = default;
        ~flow()
        {
            for (auto m : modules)
            {
                delete m;
            }
            modules.clear();
        }
        template <class T, typename... ARGS>
        T *create(ARGS... args)
        {
            auto ptr = new T(args...);
            auto ptr_cast = dynamic_cast<module *>(ptr);
            if (ptr_cast)
            {
                modules.push_back(ptr_cast);
            }
            return ptr;
        }

        std::vector<module *> &getModules() { return modules; }
        void setEntry(module *ptr) { entry_module = ptr; }

        virtual void run() override final
        {

            if (!entry_module)
                return;
            if (!entry_module->isReady())
                return;
            walk(dynamic_cast<vertex *>(entry_module),
                 [](vertex *v)
                 {
                     static_cast<module *>(v)->run();
                     return 0;
                 });
        }

        module *entry_module = nullptr;
        std::vector<module *> modules;
    };
}

#endif